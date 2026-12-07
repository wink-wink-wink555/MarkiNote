"""Durable compensation for conversation-triggered file rollbacks."""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import shutil
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from markinote_api.modules.conversations.repository import ConversationData, ConversationRepository
from markinote_api.modules.operations.backup import SAGA_TERMINAL_STAGES, BackupCapacityError, BackupManager
from markinote_api.platform.errors import Problem
from markinote_api.platform.io import atomic_write_json, resource_lock
from markinote_api.platform.metrics import OPERATION_ROLLBACK_ATTEMPTS
from markinote_api.platform.paths import resolve_under_root, validate_storage_id

LOGGER = logging.getLogger(__name__)

TERMINAL_STAGES = SAGA_TERMINAL_STAGES
RECOVERY_STAGES = TERMINAL_STAGES | {
    "snapshotting", "prepared", "rolling_back", "files_rolled_back", "persisting",
    "compensating", "compensation_failed",
}


def prune_removed_proposals(
    conversation: ConversationData,
    *,
    removed_messages: list[Any] | None = None,
    rolled_back_steps: list[dict[str, Any]] | None = None,
) -> None:
    proposals = conversation.get("_proposals")
    rolled_back = {
        (step["group_id"], step["operation_index"]) for step in (rolled_back_steps or [])
    }
    reverted_approvals: set[str] = set()
    for message in removed_messages or []:
        metadata = message.get("_tool_meta") if isinstance(message, dict) else None
        if not isinstance(metadata, dict):
            continue
        info = metadata.get("backup_info")
        resolution_id = metadata.get("resolved_approval_id")
        group_id = metadata.get("backup_group_id")
        operation_index = info.get("operation_index") if isinstance(info, dict) else None
        if (
            isinstance(resolution_id, str)
            and isinstance(group_id, str)
            and isinstance(operation_index, int)
            and not isinstance(operation_index, bool)
            and (group_id, operation_index) in rolled_back
        ):
            reverted_approvals.add(resolution_id)

    retained_ids = set()
    for message in conversation.get("messages", []):
        if not isinstance(message, dict):
            continue
        metadata = message.get("_tool_meta")
        if not isinstance(metadata, dict):
            continue
        approval = metadata.get("approval")
        if isinstance(approval, dict) and isinstance(approval.get("id"), str):
            retained_ids.add(approval["id"])
            if approval["id"] in reverted_approvals:
                # The proposal was retained, but its later execution message
                # and file modification were undone. Never reopen the old
                # permission as a pending operation.
                metadata["status"] = "rolled_back"
                metadata["code"] = "operation_rolled_back"
                metadata["result"] = "The approved operation was rolled back with the removed history."
                approval["status"] = "approved"
                message["content"] = metadata["result"]
    if isinstance(proposals, dict):
        conversation["_proposals"] = {
            key: value for key, value in proposals.items() if key in retained_ids
        }


class ConversationRollbackSaga:
    """Write-ahead Saga log for rollback-then-truncate workflows.

    The repository and the Markdown library cannot share a transaction. Before
    touching either, this coordinator snapshots every affected library path and
    the corresponding backup manifests. An interrupted or failed Saga therefore
    has one deterministic recovery action: restore the pre-truncate file and
    manifest state, then leave the conversation unchanged.
    """

    def __init__(self, backup_manager: BackupManager):
        self.backup_manager = backup_manager
        self.root = Path(backup_manager.backup_dir).resolve() / "conversation-sagas"
        self.root.mkdir(parents=True, exist_ok=True)

    def recover(self, repository: ConversationRepository, conversation_id: str) -> None:
        """Resolve non-terminal records before accepting another truncation."""
        with resource_lock(self.backup_manager.library_dir), resource_lock(self.backup_manager.backup_dir):
            self._recover_locked(repository, conversation_id)

    def _recover_locked(self, repository: ConversationRepository, conversation_id: str) -> None:
        for directory in self.root.iterdir():
            if (
                not directory.is_dir() or directory.is_symlink() or directory.is_junction()
                or (not (directory / "record.json").is_file() and any(directory.iterdir()))
            ):
                raise Problem(
                    503, "conversation_saga_journal_corrupt", "Conversation recovery journal is corrupt",
                    "Recovery material cannot be safely associated with its rollback transaction.",
                )
        for record_path in sorted(self.root.glob("*/record.json")):
            try:
                record = self._read_record(record_path)
            except (OSError, ValueError, json.JSONDecodeError) as error:
                raise Problem(
                    503,
                    "conversation_saga_journal_corrupt",
                    "Conversation recovery journal is corrupt",
                    "File rollback safety cannot be established until the Saga journal is repaired.",
                ) from error
            if record.get("conversation_id") != conversation_id:
                continue
            stage = str(record.get("stage", ""))
            if stage in TERMINAL_STAGES:
                # Compact records written by older versions too. A crash after
                # the terminal decision but before payload cleanup must not
                # retain conversation text indefinitely.
                self._release_terminal_payload(record_path, record)
                continue
            if stage == "snapshotting":
                # No rollback can start until the record reaches `prepared`.
                self._transition(record_path, record, "abandoned_before_rollback")
                continue
            if stage == "prepared":
                # No step can alter the live library before the durable
                # in-flight state. Abandoning doesn't need to restore a file.
                self._transition(record_path, record, "abandoned_before_rollback")
                continue

            current = repository.get(conversation_id)
            if (
                stage in {"files_rolled_back", "persisting"}
                and current is not None
                and current.get("_last_truncate_saga") == record.get("id")
            ):
                self._transition(record_path, record, "committed")
                continue

            errors = self._restore(record_path.parent, record)
            if errors:
                self._transition(
                    record_path,
                    record,
                    "compensation_failed",
                    compensation_errors=errors,
                )
                raise Problem(
                    503,
                    "conversation_saga_recovery_failed",
                    "Conversation recovery failed",
                    "A previous file rollback could not be compensated; retry after repairing storage.",
                    extra={"recoveryId": record.get("id")},
                )
            self._transition(
                record_path,
                record,
                "recovered_compensated",
                compensation_errors=[],
            )

    def delete_terminal_records(self, conversation_id: str) -> int:
        """Delete terminal Saga history for a conversation being deleted.

        Non-terminal and corrupt records are recovery evidence and are never
        removed here. Corruption or an I/O failure therefore blocks the caller
        before the conversation repository is changed.
        """
        with resource_lock(self.backup_manager.backup_dir):
            return self._delete_terminal_records_locked(conversation_id)

    def _delete_terminal_records_locked(self, conversation_id: str) -> int:
        removed = 0
        for record_path in sorted(self.root.glob("*/record.json")):
            if record_path.parent.is_symlink():
                raise Problem(
                    503,
                    "conversation_saga_journal_corrupt",
                    "Conversation recovery journal is corrupt",
                    "Conversation deletion cannot establish its data lifecycle until the Saga journal is repaired.",
                )
            try:
                record = self._read_record(record_path)
            except (OSError, ValueError, json.JSONDecodeError) as error:
                raise Problem(
                    503,
                    "conversation_saga_journal_corrupt",
                    "Conversation recovery journal is corrupt",
                    "Conversation deletion cannot establish its data lifecycle until the Saga journal is repaired.",
                ) from error
            if (
                record.get("conversation_id") != conversation_id
                or str(record.get("stage", "")) not in TERMINAL_STAGES
            ):
                continue
            try:
                shutil.rmtree(record_path.parent)
            except OSError as error:
                LOGGER.exception(
                    "conversation terminal Saga cleanup failed",
                    extra={"conversation_id": conversation_id},
                )
                raise Problem(
                    503,
                    "conversation_saga_cleanup_failed",
                    "Conversation recovery history cleanup failed",
                    "The terminal recovery history could not be removed; retry after repairing storage.",
                ) from error
            removed += 1
        return removed

    def list_recovery(self, limit: int = 50) -> list[dict[str, Any]]:
        """Expose state and record identity only, never conversation content."""
        items: list[dict[str, Any]] = []
        with resource_lock(self.backup_manager.backup_dir):
            for record_dir in sorted(self.root.iterdir(), reverse=True):
                if len(items) == limit:
                    break
                if not record_dir.is_dir() or record_dir.is_symlink() or record_dir.is_junction():
                    continue
                try:
                    recovery_id = validate_storage_id(record_dir.name, "recovery ID")
                except ValueError:
                    continue
                items.append(self.recovery_status(recovery_id, verify=False))
        return items

    def recovery_status(self, recovery_id: str, *, verify: bool = True) -> dict[str, Any]:
        try:
            validate_storage_id(recovery_id, "recovery ID")
            directory, _ = resolve_under_root(self.root, recovery_id, allow_root=False)
        except ValueError as error:
            raise Problem(400, "invalid_recovery_id", "Invalid recovery identifier",
                          "The recovery record identifier is invalid.") from error
        with resource_lock(self.backup_manager.backup_dir):
            if not directory.is_dir():
                raise Problem(404, "recovery_not_found", "Recovery record not found",
                              "The requested recovery record does not exist.")
            result: dict[str, Any] = {
                "id": recovery_id,
                "conversation_id": None,
                "stage": "unknown",
                "integrity": "invalid",
                "recovery_required": True,
                "snapshot_count": 0,
                "step_count": 0,
            }
            try:
                path, _ = resolve_under_root(directory, "record.json", allow_root=False)
                record = self._read_record(path)
                stage = record.get("stage")
                if stage not in RECOVERY_STAGES:
                    return result
                conversation_id = record.get("conversation_id")
                if not isinstance(conversation_id, str):
                    return result
                validate_storage_id(conversation_id, "conversation ID")
                snapshots = record.get("path_snapshots", [])
                steps = record.get("steps", [])
                if not isinstance(snapshots, list) or not isinstance(steps, list):
                    return result
                result.update(
                    conversation_id=conversation_id,
                    stage=stage,
                    recovery_required=stage not in TERMINAL_STAGES,
                    snapshot_count=len(snapshots),
                    step_count=len(steps),
                    integrity="released" if stage in TERMINAL_STAGES else "unverified",
                )
                if verify and stage not in TERMINAL_STAGES and record.get("version") == 2:
                    for entry in snapshots:
                        if not isinstance(entry, dict):
                            raise ValueError("invalid snapshot record")
                        if entry.get("existed"):
                            snapshot, _ = resolve_under_root(directory, entry["snapshot"], allow_root=False)
                            self._verify_snapshot(snapshot, entry)
                    result["integrity"] = "verified"
            except (OSError, ValueError, KeyError, TypeError):
                result["integrity"] = "invalid"
            return result

    def execute(
        self,
        repository: ConversationRepository,
        conversation: ConversationData,
        target_messages: list[Any],
        steps: list[dict[str, Any]],
    ) -> tuple[bool, list[dict[str, Any]]]:
        """Rollback selected operations and persist truncation, or compensate."""
        # Application writes and backup retention share these locks. Keep
        # rollback/compensation isolated from other application mutations.
        # No model or other network provider is called in this section.
        with resource_lock(self.backup_manager.library_dir), resource_lock(self.backup_manager.backup_dir):
            return self._execute_locked(repository, conversation, target_messages, steps)

    def _execute_locked(
        self,
        repository: ConversationRepository,
        conversation: ConversationData,
        target_messages: list[Any],
        steps: list[dict[str, Any]],
    ) -> tuple[bool, list[dict[str, Any]]]:
        saga_id = f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%S%f')}_{uuid.uuid4().hex[:8]}"
        saga_dir = self.root / saga_id
        saga_dir.mkdir(parents=False, exist_ok=False)
        record_path = saga_dir / "record.json"
        record: dict[str, Any] = {
            "version": 2,
            "id": saga_id,
            "conversation_id": conversation["id"],
            "stage": "snapshotting",
            "recovery_action": "restore_pre_truncate_files",
            "created_at": datetime.now(UTC).isoformat(),
            "updated_at": datetime.now(UTC).isoformat(),
            "steps": copy.deepcopy(steps),
            "target_messages": copy.deepcopy(target_messages),
            "target_message_count": len(target_messages),
            "path_snapshots": [],
            "manifest_snapshots": {},
            "rollback_results": [],
            "compensation_errors": [],
        }
        try:
            self._capture_pre_state(saga_dir, record)
        except BackupCapacityError as error:
            # No live changes were possible. Dispose of this incomplete
            # snapshot transaction so a rejected truncation consumes no quota.
            shutil.rmtree(saga_dir)
            raise Problem(
                409, "conversation_rollback_capacity", "Recovery quota exceeded", str(error)
            ) from error
        except (OSError, ValueError) as error:
            if record_path.exists():
                self._transition(record_path, record, "abandoned_before_rollback")
            else:
                shutil.rmtree(saga_dir)
            raise Problem(
                503, "conversation_snapshot_failed", "Recovery snapshot unavailable",
                "The rollback snapshot was not completed. Documents were left unchanged.",
            ) from error
        self._transition(record_path, record, "prepared")

        rollback_results: list[dict[str, Any]] = []
        for position, step in enumerate(steps):
            self._transition(record_path, record, "rolling_back", current_step=position, step_in_flight=True)
            group_id = str(step["group_id"])
            operation_index = step.get("operation_index")
            try:
                if not isinstance(operation_index, int) or isinstance(operation_index, bool):
                    raise ValueError("rollback must identify one exact operation")
                ok, message = self.backup_manager.rollback_operation(group_id, operation_index)
            except Exception:
                LOGGER.exception(
                    "conversation Saga rollback step failed",
                    extra={"conversation_id": str(conversation["id"])},
                )
                ok, message = False, "Rollback failed; see correlated server telemetry."
            OPERATION_ROLLBACK_ATTEMPTS.labels(
                "conversation_saga", "success" if ok else "failure"
            ).inc()
            outcome = {"group_id": group_id, "success": bool(ok), "message": str(message)}
            rollback_results.append(outcome)
            record["rollback_results"] = copy.deepcopy(rollback_results)
            if ok:
                # The successful step and its observed resource and manifest
                # states form the next compensation checkpoint.
                record["expected_paths"], record["expected_manifests"] = self._current_state(record)
                if group_id not in record["applied_groups"]:
                    record["applied_groups"].append(group_id)
                record["step_in_flight"] = False
                atomic_write_json(record_path, record)
            if not ok:
                record["failed_group"] = group_id
                errors = self._restore(saga_dir, record)
                stage = "rollback_failed_compensated" if not errors else "compensation_failed"
                self._transition(
                    record_path,
                    record,
                    stage,
                    compensation_errors=errors,
                )
                if errors:
                    outcome["message"] = f"{message}; compensation incomplete: recovery {record['id']}"
                return False, rollback_results

        self._transition(record_path, record, "files_rolled_back", current_step=None)
        target = copy.deepcopy(conversation)
        target["messages"] = copy.deepcopy(target_messages)
        prune_removed_proposals(
            target,
            removed_messages=conversation.get("messages", [])[len(target_messages):],
            rolled_back_steps=steps,
        )
        target["_last_truncate_saga"] = record["id"]
        self._transition(record_path, record, "persisting")
        try:
            repository.save(target)
        except Exception:
            LOGGER.exception(
                "conversation Saga repository save failed",
                extra={"conversation_id": str(conversation["id"])},
            )
            # A database driver may report a commit acknowledgement failure
            # after the transaction actually became durable. Read-after-error
            # prevents us from compensating files for an already-truncated
            # conversation.
            try:
                persisted = repository.get(str(conversation["id"]))
            except Exception as read_error:
                # The database could have committed. Without an authoritative
                # read, do not overwrite the rolled-back files.
                self._transition(
                    record_path, record, "persisting",
                    persistence_error="repository_commit_outcome_unknown",
                )
                raise Problem(
                    503, "conversation_saga_recovery_pending", "Conversation commit outcome unknown",
                    "Recovery is retained until storage can establish whether the rollback committed.",
                    extra={"recoveryId": record["id"]},
                ) from read_error
            if persisted is not None and persisted.get("_last_truncate_saga") == record["id"]:
                self._transition(
                    record_path,
                    record,
                    "committed",
                    persistence_warning="repository_commit_acknowledgement_uncertain",
                )
                return True, rollback_results
            errors = self._restore(saga_dir, record)
            stage = "persistence_failed_compensated" if not errors else "compensation_failed"
            self._transition(
                record_path,
                record,
                stage,
                persistence_error="repository_save_failed",
                compensation_errors=errors,
            )
            if errors:
                LOGGER.error(
                    "conversation recovery requires review",
                    extra={"recovery_id": record["id"]},
                )
            raise
        self._transition(record_path, record, "committed")
        return True, rollback_results

    def _capture_pre_state(self, saga_dir: Path, record: dict[str, Any]) -> None:
        manifests: dict[str, Any] = {}
        selected_paths: set[str] = set()
        for step in record["steps"]:
            group_id = str(step["group_id"])
            manifest = self.backup_manager.get_group_manifest(group_id)
            if not isinstance(manifest, dict):
                continue
            if manifest.get("conversation_id") != record["conversation_id"]:
                raise ValueError("backup group is unrelated to conversation")
            manifests[group_id] = copy.deepcopy(manifest)
            operation_index = step.get("operation_index")
            if not isinstance(operation_index, int) or isinstance(operation_index, bool):
                raise ValueError("rollback scope is unavailable")
            operations = manifest.get("operations", [])
            for operation in operations if isinstance(operations, list) else []:
                if not isinstance(operation, dict):
                    continue
                if isinstance(operation_index, int) and operation.get("index") != operation_index:
                    continue
                for key in ("path", "target_path", "after_path"):
                    value = operation.get(key)
                    if isinstance(value, str) and value:
                        target, relative = resolve_under_root(
                            self.backup_manager.library_dir,
                            value,
                            allow_root=False,
                        )
                        selected_paths.add(relative)

        record["manifest_snapshots"] = manifests
        snapshots: list[dict[str, Any]] = []
        total_snapshot_bytes = 0
        selected_roots: list[Path] = []
        for relative in sorted(selected_paths, key=lambda value: (value.count("/"), value)):
            target, normalized = resolve_under_root(
                self.backup_manager.library_dir, relative, allow_root=False
            )
            # A parent snapshot already covers all child resources. Restoring
            # overlapping snapshots independently risks inconsistent states.
            if any(target == parent or target.is_relative_to(parent) for parent in selected_roots):
                continue
            selected_roots.append(target)
            entry: dict[str, Any] = {"path": normalized, "existed": target.exists(), "fingerprint": None}
            if target.exists():
                entry["fingerprint"] = self.backup_manager._path_fingerprint(target)
                entry["bytes"] = self.backup_manager._path_size(target)
                entry["snapshot"] = f"snapshots/{len(snapshots):04d}"
                total_snapshot_bytes += entry["bytes"]
            snapshots.append(entry)
        record["path_snapshots"] = snapshots
        paths, manifest_states = self._current_state(record)
        record["expected_paths"] = paths
        record["expected_manifests"] = manifest_states
        record["applied_groups"] = []
        record["step_in_flight"] = False
        # Reserve enough for snapshot data, the journal and its temporary
        # atomic replacement, plus bounded per-step metadata.
        record_bytes = len(json.dumps(record, ensure_ascii=False, indent=2).encode("utf-8"))
        self.backup_manager.check_saga_capacity(
            total_snapshot_bytes + 2 * record_bytes + 1024 * (1 + len(record["steps"]))
        )
        atomic_write_json(saga_dir / "record.json", record)
        for entry in snapshots:
            if entry["existed"]:
                target, _ = resolve_under_root(self.backup_manager.library_dir, entry["path"], allow_root=False)
                snapshot = saga_dir / entry["snapshot"]
                self._copy_path(target, snapshot)
                self._verify_snapshot(snapshot, entry)

    @staticmethod
    def _manifest_fingerprint(manifest: dict[str, Any]) -> str:
        payload = json.dumps(manifest, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    def _current_state(self, record: dict[str, Any]) -> tuple[dict[str, str | None], dict[str, str]]:
        paths: dict[str, str | None] = {}
        manifests: dict[str, str] = {}
        for entry in record["path_snapshots"]:
            relative = entry["path"]
            target, _ = resolve_under_root(self.backup_manager.library_dir, relative, allow_root=False)
            paths[relative] = self.backup_manager._path_fingerprint(target) if target.exists() else None
        for group_id in record["manifest_snapshots"]:
            validate_storage_id(group_id, "backup group ID")
            group_dir = self.backup_manager.backup_dir / group_id
            with resource_lock(group_dir):
                manifest = self.backup_manager._load_manifest(group_dir)
            manifests[group_id] = self._manifest_fingerprint(manifest)
        return paths, manifests

    def _verify_snapshot(self, snapshot: Path, entry: dict[str, Any]) -> None:
        if (
            not isinstance(entry.get("fingerprint"), str)
            or self.backup_manager._path_size(snapshot) != entry.get("bytes")
            or self.backup_manager._path_fingerprint(snapshot) != entry["fingerprint"]
        ):
            raise ValueError("Saga snapshot failed integrity verification")

    def _restore(self, saga_dir: Path, record: dict[str, Any]) -> list[str]:
        # A legacy unfinished Saga cannot prove which state is safe to
        # overwrite. Retain its journal and snapshots for operator review.
        if record.get("version") != 2:
            return ["recovery_state_unverifiable"]
        try:
            paths, manifest_states = self._current_state(record)
            expected_paths = record["expected_paths"]
            expected_manifests = record["expected_manifests"]
            manifests = record["manifest_snapshots"]
            applied_groups = set(record["applied_groups"])
            snapshots = record["path_snapshots"]
            before_paths = {entry["path"]: entry["fingerprint"] for entry in snapshots}
            before_manifests = {
                group: self._manifest_fingerprint(manifest) for group, manifest in manifests.items()
            }
            # An interrupted in-flight operation has no durable completion
            # checkpoint. A failed rollback can change its own manifest to
            # retain integrity evidence; do not overwrite that evidence.
            if record.get("step_in_flight") and record.get("stage") != "compensating":
                if paths != expected_paths:
                    return ["rollback_step_state_unverifiable"]
                failed_group = record.get("failed_group")
                for group, fingerprint in manifest_states.items():
                    if fingerprint != expected_manifests[group] and (
                        group != failed_group or group in applied_groups
                    ):
                        return ["rollback_manifest_state_unverifiable"]

            # Validate every path and required recovery image before touching
            # any live file. For a partially compensated transaction, an
            # already restored path is idempotent and needs no further write.
            pending_paths: list[tuple[Path, Path | None]] = []
            for entry in snapshots:
                relative = entry["path"]
                actual = paths[relative]
                if actual not in {expected_paths[relative], before_paths[relative]}:
                    return ["live_state_changed"]
                if actual == before_paths[relative]:
                    continue
                target, _ = resolve_under_root(self.backup_manager.library_dir, relative, allow_root=False)
                snapshot = None
                if entry["existed"]:
                    snapshot = resolve_under_root(saga_dir, entry["snapshot"], allow_root=False)[0]
                    self._verify_snapshot(snapshot, entry)
                pending_paths.append((target, snapshot))
            for group in applied_groups:
                if manifest_states[group] not in {expected_manifests[group], before_manifests[group]}:
                    return ["backup_manifest_changed"]

            # Preserve a durable restoration boundary. If the process is
            # interrupted, verified pre-state paths are skipped on retry.
            self._transition(saga_dir / "record.json", record, "compensating", step_in_flight=False)
            for target, snapshot in pending_paths:
                if snapshot is None:
                    self._remove_path(target)
                else:
                    self.backup_manager._restore_snapshot(snapshot, target)
            for group in applied_groups:
                if manifest_states[group] == before_manifests[group]:
                    continue
                group_dir = self.backup_manager.backup_dir / validate_storage_id(group, "backup group ID")
                with resource_lock(group_dir):
                    atomic_write_json(group_dir / "manifest.json", manifests[group])
        except (OSError, ValueError, KeyError, TypeError):
            LOGGER.exception(
                "conversation Saga compensation could not be verified",
                extra={"conversation_id": str(record.get("conversation_id", ""))},
            )
            return ["compensation_verification_failed"]
        return []

    @staticmethod
    def _copy_path(source: Path, destination: Path) -> None:
        BackupManager._copy_path(source, destination)

    @staticmethod
    def _remove_path(path: Path) -> None:
        if path.is_symlink() or path.is_file():
            path.unlink(missing_ok=True)
        elif path.is_dir():
            shutil.rmtree(path)

    @staticmethod
    def _read_record(path: Path) -> dict[str, Any]:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError("invalid conversation Saga record")
        return value

    @classmethod
    def _transition(cls, path: Path, record: dict[str, Any], stage: str, **values: Any) -> None:
        record.update(values)
        record["stage"] = stage
        record["updated_at"] = datetime.now(UTC).isoformat()
        if stage in TERMINAL_STAGES:
            cls._compact_terminal_record(record)
        atomic_write_json(path, record)
        if stage in TERMINAL_STAGES:
            # Recovery payloads can be as large as the modified resources. Once
            # the Saga is terminal, retain only its compact decision/outcome
            # record and release data that can no longer be replayed.
            shutil.rmtree(path.parent / "snapshots", ignore_errors=True)

    @classmethod
    def _release_terminal_payload(cls, path: Path, record: dict[str, Any]) -> None:
        if cls._compact_terminal_record(record):
            atomic_write_json(path, record)
        # A previous process may have committed the compact record and crashed
        # before deleting the physical snapshots. Retrying is always safe.
        shutil.rmtree(path.parent / "snapshots", ignore_errors=True)

    @staticmethod
    def _compact_terminal_record(record: dict[str, Any]) -> bool:
        changed = False
        missing = object()
        target_messages = record.pop("target_messages", missing)
        if target_messages is not missing:
            changed = True
        if isinstance(target_messages, list) and "target_message_count" not in record:
            record["target_message_count"] = len(target_messages)
        if record.get("path_snapshots") != []:
            record["path_snapshots"] = []
            changed = True
        if record.get("manifest_snapshots") != {}:
            record["manifest_snapshots"] = {}
            changed = True
        for key in ("expected_paths", "expected_manifests", "applied_groups"):
            if key in record:
                record.pop(key)
                changed = True
        if "recovery_payload_released_at" not in record:
            record["recovery_payload_released_at"] = datetime.now(UTC).isoformat()
            changed = True
        return changed
