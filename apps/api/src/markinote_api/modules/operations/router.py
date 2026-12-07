"""Audited backup inspection and rollback use cases."""
from __future__ import annotations

import logging
from contextlib import nullcontext, suppress
from enum import StrEnum
from typing import Any, Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from markinote_api.platform.errors import Problem
from markinote_api.platform.metrics import OPERATION_ROLLBACK_ATTEMPTS
from markinote_api.platform.paths import PathValidationError

router = APIRouter(prefix="/api/v1/operations", tags=["operations"])
LOGGER = logging.getLogger(__name__)


class RollbackRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    backup_group_id: str = Field(min_length=1, max_length=128, alias="backupGroupId")
    # Whole-group rollback is intentionally not exposed: it can span multiple
    # files and cannot promise atomic compensation. Callers must select the
    # exact operation they intend to restore.
    operation_index: int = Field(ge=0, alias="operationIndex")


class BackupState(StrEnum):
    ACTIVE = "active"
    COMPLETED = "completed"
    ABANDONED = "abandoned"
    QUARANTINED = "quarantined"


class BackupManifest(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str
    timestamp: str | None = None
    conversation_id: str | None = None
    state: BackupState | None = None
    completed_at: str | None = None
    operations: list[dict[str, Any]] = Field(default_factory=list)


class BackupListResponse(BaseModel):
    items: list[BackupManifest]


class RollbackResponse(BaseModel):
    success: Literal[True] = True
    message: str


class RecoveryStatus(BaseModel):
    id: str
    conversation_id: str | None
    stage: str
    integrity: Literal["verified", "unverified", "invalid", "released"]
    recovery_required: bool
    snapshot_count: int
    step_count: int


class BackupQuota(BaseModel):
    max_bytes: int
    group_bytes: int
    saga_bytes: int
    total_bytes: int


class RecoveryListResponse(BaseModel):
    items: list[RecoveryStatus]
    quota: BackupQuota | None


@router.get("/backups", response_model=BackupListResponse)
def list_backups(request: Request, limit: int = Query(default=50, ge=1, le=200)) -> dict[str, Any]:
    return {"items": request.app.state.backup_manager.list_backups(limit=limit)}


@router.get("/recovery", response_model=RecoveryListResponse)
def list_recovery(request: Request, limit: int = Query(default=50, ge=1, le=200)) -> dict[str, Any]:
    sagas = request.app.state.conversation_service.rollback_sagas
    manager = request.app.state.backup_manager
    quota = None
    # A damaged record must be visible to the operator even when quota
    # cannot be established from all of its recovery material.
    with suppress(OSError, ValueError):
        quota = manager.quota_usage()
    return {"items": sagas.list_recovery(limit), "quota": quota}


@router.get("/recovery/{recovery_id}", response_model=RecoveryStatus)
def get_recovery(recovery_id: str, request: Request) -> dict[str, Any]:
    return request.app.state.conversation_service.rollback_sagas.recovery_status(recovery_id)


@router.post("/rollback", response_model=RollbackResponse)
def rollback_operation(body: RollbackRequest, request: Request) -> dict[str, Any]:
    manager = request.app.state.backup_manager
    try:
        manifest = manager.get_group_manifest(body.backup_group_id)
    except PathValidationError as error:
        raise Problem(
            400,
            "invalid_backup_id",
            "Invalid backup identifier",
            "The backup identifier does not match the accepted format.",
        ) from error
    if manifest is None:
        raise Problem(404, "backup_not_found", "Backup not found", "The requested backup group does not exist.")

    conversation_id = manifest.get("conversation_id")
    guard = (
        request.app.state.agent_service.exclusive_conversation(str(conversation_id))
        if conversation_id
        else nullcontext()
    )
    with guard:
        try:
            ok, message = manager.rollback_operation(body.backup_group_id, body.operation_index)
        except Exception:
            OPERATION_ROLLBACK_ATTEMPTS.labels("v1_api", "failure").inc()
            raise
        OPERATION_ROLLBACK_ATTEMPTS.labels(
            "v1_api", "success" if ok else "failure"
        ).inc()
        request.app.state.command_journal.audit(
            request_id=request.state.request_id,
            conversation_id=str(conversation_id) if conversation_id else None,
            action="rollback",
            target=body.backup_group_id,
            outcome="completed" if ok else "failed",
            details={"operation_index": body.operation_index},
        )
        if ok and conversation_id:
            try:
                request.app.state.conversation_service.record_rollback(
                    str(conversation_id), body.backup_group_id, body.operation_index
                )
            except Exception:
                # The backup manifest is the authoritative rollback receipt.
                # History display will reconcile it on the next read.
                LOGGER.exception("rollback history receipt persistence failed")
    if not ok:
        raise Problem(409, "rollback_failed", "Rollback failed", message)
    return {"success": True, "message": message}
