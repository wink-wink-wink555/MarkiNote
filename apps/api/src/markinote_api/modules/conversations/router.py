"""Typed conversation HTTP adapter."""
from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Request, status
from pydantic import BaseModel, ConfigDict, Field, model_validator

from markinote_api.modules.agent.schemas import TurnScope
from markinote_api.modules.agent.service import AgentService
from markinote_api.modules.conversations.service import ConversationService
from markinote_api.modules.conversations.tasks import pending_tasks
from markinote_api.platform.errors import Problem

router = APIRouter(prefix="/api/v1/conversations", tags=["conversations"])


def get_service(request: Request) -> ConversationService:
    return request.app.state.conversation_service


def get_agent_service(request: Request) -> AgentService:
    return request.app.state.agent_service


class PendingTask(BaseModel):
    id: str
    revision: int
    title: str
    reason: str
    targets: list[str]
    approval_ids: list[str]
    mode: Literal["edit", "review"] | None = None


class ConversationSummary(BaseModel):
    pending_count: int = 0
    model_config = ConfigDict(extra="allow")
    id: str
    title: str
    created_at: str | None = None
    updated_at: str | None = None
    message_count: int = 0


class ConversationList(BaseModel):
    items: list[ConversationSummary]


class ConversationMessage(BaseModel):
    model_config = ConfigDict(extra="allow")
    role: Literal["user", "assistant", "tool"]
    content: str
    message_id: str | None = None
    message_kind: Literal["message", "approval_decision"] | None = None
    tool_calls: list[dict[str, Any]] | None = None
    tool_call_id: str | None = None
    tool_meta: dict[str, Any] | None = None
    reasoning: str | None = None
    attachments: list[str] | None = None
    context_file: str | None = None
    scope: TurnScope | None = None


class ConversationDetail(BaseModel):
    id: str
    title: str
    revision: int | None = None
    messages: list[ConversationMessage]
    tasks: list[PendingTask] = Field(default_factory=list)


class ConversationEnvelope(BaseModel):
    conversation: ConversationDetail


class RenameConversation(BaseModel):
    title: str = Field(min_length=1, max_length=100)


class PartialAssistant(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    content: str = Field(default="", max_length=32 * 1024)
    reasoning: str = Field(default="", max_length=32 * 1024)
    expected_revision: int | None = Field(default=None, ge=0, alias="expectedRevision")


class TruncateConversation(BaseModel):
    user_message_number: int | None = Field(default=None, ge=0)
    message_id: str | None = Field(default=None, min_length=1, max_length=100)
    expected_revision: int | None = Field(default=None, ge=0)
    include_user_message: bool = True

    @model_validator(mode="after")
    def validate_selector(self) -> TruncateConversation:
        if (self.user_message_number is None) == (self.message_id is None):
            raise ValueError("Provide either message_id or user_message_number")
        return self


class RenameConversationResponse(BaseModel):
    success: Literal[True] = True
    title: str


class DeleteConversationResponse(BaseModel):
    success: Literal[True] = True
    backups_removed: int


class PartialAssistantResponse(BaseModel):
    success: Literal[True] = True
    saved: bool


class RollbackResult(BaseModel):
    group_id: str
    success: bool
    message: str


class TruncateConversationResponse(BaseModel):
    success: Literal[True] = True
    committed: Literal[True] = True
    message: str
    rollback_results: list[RollbackResult]
    revision: int | None = None


class StorageIssue(BaseModel):
    record: str
    code: str


class ConversationDiagnostics(BaseModel):
    backend: Literal["json", "database"]
    storage_ready: bool
    invalid_count: int
    issues: list[StorageIssue]


def _rollback_failure_detail(results: object) -> str:
    if not isinstance(results, list):
        return "Rollback could not be completed safely. The conversation and documents were left unchanged."
    messages = [
        str(item.get("message", ""))
        for item in results if isinstance(item, dict)
    ]
    if any("compensation incomplete" in message for message in messages):
        return (
            "Rollback did not commit and recovery needs review. "
            "Recovery material was retained; consult the recovery record before retrying."
        )
    if any("changed after the AI operation" in message for message in messages):
        return (
            "Rollback was stopped because a related document changed after the AI operation. "
            "To protect the newer edits, the conversation and documents were left unchanged."
        )
    if any(
        "snapshot is unavailable" in message or "older backup cannot verify" in message
        or "backup does not exist" in message or "备份不存在" in message
        for message in messages
    ):
        return (
            "Rollback was stopped because the required recovery data is unavailable. "
            "The conversation and documents were left unchanged."
        )
    return "Rollback could not be completed safely. The conversation and documents were left unchanged."


@router.get("", response_model=ConversationList)
def list_conversations(service: ConversationService = Depends(get_service)) -> ConversationList:
    return ConversationList(items=[ConversationSummary.model_validate(item) for item in service.list()])


@router.get("/_diagnostics", response_model=ConversationDiagnostics)
def conversation_diagnostics(
    service: ConversationService = Depends(get_service),
) -> dict[str, Any]:
    return service.diagnostics()


@router.get("/{conversation_id}", response_model=ConversationEnvelope)
def get_conversation(
    conversation_id: str,
    service: ConversationService = Depends(get_service),
) -> ConversationEnvelope:
    return ConversationEnvelope(
        conversation=ConversationDetail.model_validate(service.get_display(conversation_id))
    )


@router.get("/{conversation_id}/tasks", response_model=list[PendingTask])
def list_tasks(conversation_id: str, service: ConversationService = Depends(get_service)) -> list[PendingTask]:
    return [PendingTask.model_validate(task) for task in pending_tasks(service.get_raw(conversation_id))]


@router.patch("/{conversation_id}", response_model=RenameConversationResponse)
def rename_conversation(
    conversation_id: str,
    body: RenameConversation,
    service: ConversationService = Depends(get_service),
    agent_service: AgentService = Depends(get_agent_service),
) -> dict[str, object]:
    with agent_service.exclusive_conversation(conversation_id):
        return {"success": True, "title": service.rename(conversation_id, body.title)}


@router.delete(
    "/{conversation_id}",
    status_code=status.HTTP_200_OK,
    response_model=DeleteConversationResponse,
)
def delete_conversation(
    conversation_id: str,
    service: ConversationService = Depends(get_service),
    agent_service: AgentService = Depends(get_agent_service),
) -> dict[str, object]:
    with agent_service.exclusive_conversation(conversation_id):
        return {"success": True, "backups_removed": service.delete(conversation_id)}


@router.post("/{conversation_id}/partial", response_model=PartialAssistantResponse)
def save_partial(
    conversation_id: str,
    body: PartialAssistant,
    service: ConversationService = Depends(get_service),
    agent_service: AgentService = Depends(get_agent_service),
) -> dict[str, object]:
    with agent_service.exclusive_conversation(conversation_id):
        return {
            "success": True,
            "saved": service.save_partial(
                conversation_id, body.content, body.reasoning, expected_revision=body.expected_revision
            ),
        }


@router.post("/{conversation_id}/truncate", response_model=TruncateConversationResponse,
             response_model_exclude_none=True)
def truncate(
    conversation_id: str,
    body: TruncateConversation,
    service: ConversationService = Depends(get_service),
    agent_service: AgentService = Depends(get_agent_service),
) -> dict[str, object]:
    with agent_service.exclusive_conversation(conversation_id):
        result = service.truncate(
            conversation_id, body.user_message_number, body.include_user_message,
            message_id=body.message_id, expected_revision=body.expected_revision,
        )
        if result.get("committed") is not True:
            raise Problem(
                409,
                "conversation_truncate_not_committed",
                "Conversation rollback was not committed",
                _rollback_failure_detail(result.get("rollback_results", [])),
                extra={"rollbackResults": result.get("rollback_results", [])},
            )
        return {
            "success": True,
            **result,
        }
