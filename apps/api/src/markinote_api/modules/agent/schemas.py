"""Typed AI HTTP contracts."""
from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, RootModel, SecretStr, field_validator

Locale = Literal["zh-CN", "en", "fr", "ja"]
Intent = Literal["auto", "ask", "edit", "review"]
WritePolicy = Literal["read_only", "review_only", "authorized", "approval_decision"]
MessageKind = Literal["message", "approval_decision"]


class TurnScope(BaseModel):
    write_enabled: bool
    intent: str
    requested_intent: Intent | None = None
    intent_reason: str | None = None
    write_policy: WritePolicy | None = None
    language: Locale | None = None
    reply_language: Locale | None = None
    task_action: Literal["resume", "cancel"] | None = None
    one_time_authorization: bool | None = None
    editable_files: list[str]
    writable_directories: list[str]
    fresh_context: bool
    run_id: str
    origin_run_id: str | None = None
    task_id: str | None = None
    targets: list[str] = Field(default_factory=list)
    selected_target: str | None = None
    submitted_context: str | None = None
    selection: str | None = None
    approval_id: str | None = None
    approval_decision: Literal["approve", "deny"] | None = None
    reason: str | None = None


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str = Field(min_length=1, max_length=32 * 1024)
    conversation_id: str = Field(default="", max_length=64)
    run_id: str = Field(default="", max_length=96)
    provider: str = Field(default="deepseek", max_length=64)
    model: str = Field(default="deepseek-v4-flash", max_length=128)
    api_key: SecretStr | None = Field(default=None, repr=False)
    context_file: str = Field(default="", max_length=1024)
    attached_files: list[str] = Field(default_factory=list, max_length=100)
    editable_files: list[str] = Field(default_factory=list, max_length=100)
    context_version: str | None = Field(default=None, max_length=128)
    writable_directories: list[str] = Field(default_factory=list, max_length=100)
    fresh_context: bool = False
    language: Locale = "zh-CN"
    reply_language: Literal["auto", "interface", "zh-CN", "en", "fr", "ja"] = "auto"
    allow_write_tools: bool = False
    intent: Intent = "auto"
    task_id: str | None = Field(default=None, max_length=64)
    task_action: Literal["resume", "cancel"] | None = None
    task_revision: int | None = Field(default=None, ge=0)
    task_write_grant: bool = False
    selected_target: str | None = Field(default=None, max_length=1024)
    approval_id: str | None = Field(default=None, max_length=64)
    approval_decision: Literal["approve", "deny"] | None = None

    @field_validator("message")
    @classmethod
    def strip_message(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("message cannot be empty")
        return value


class ValidateKeyRequest(BaseModel):
    provider: str = Field(max_length=64)
    api_key: SecretStr = Field(repr=False)


class ProviderModel(BaseModel):
    id: str
    name: str


class ProviderInfo(BaseModel):
    name: str
    models: list[ProviderModel]


class ProvidersResponse(BaseModel):
    providers: dict[str, ProviderInfo]
    limits: dict[str, int]
    server_key_configured: bool = Field(alias="serverKeyConfigured")


class ValidateKeyResponse(BaseModel):
    success: bool
    message: str


class ConversationIdEventData(BaseModel):
    id: str
    message_id: str | None = None
    message_kind: MessageKind | None = None
    scope: TurnScope | None = None
    revision: int | None = None


class TokenEventData(BaseModel):
    content: str


class ToolCallEventData(BaseModel):
    call_id: str
    name: str
    args: dict[str, Any]


class ToolApprovalData(BaseModel):
    id: str
    status: Literal["pending", "processing", "approved", "denied", "failed", "expired", "recovery_required"]
    target: str
    reason: Literal["unselected_resource", "external_content", "batch_review"] = "unselected_resource"
    source: str | None = None
    destination: str | None = None
    preview: str | None = None
    preview_length: int | None = None
    preview_truncated: bool | None = None
    requested_review: bool | None = None
    expires_at: str | None = None


class ToolResultEventData(ToolCallEventData):
    result: str
    backup_info: dict[str, Any] | None = None
    backup_group_id: str | None = None
    approval: ToolApprovalData | None = None
    resolved_approval_id: str | None = None
    status: Literal["succeeded", "failed", "waiting_approval", "waiting_input", "denied", "recovery_required", "cancelled", "rolled_back"] | None = None
    code: str | None = None


class TitleEventData(BaseModel):
    title: str


class ReviewPage(BaseModel):
    text: str
    next_offset: int | None
    total: int


class DoneEventData(BaseModel):
    workflow_changed: bool = False
    reason: str | None = None
    conversation_id: str
    state: Literal["completed", "waiting_approval", "waiting_input"] = "completed"
    message_id: str | None = None
    message_kind: MessageKind | None = None
    scope: TurnScope | None = None
    revision: int | None = None


class ErrorEventData(BaseModel):
    code: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    message: str


class AgentEventEnvelope(BaseModel):
    schema_version: int = Field(default=1, alias="schemaVersion")
    run_id: str = Field(alias="runId")
    sequence: int


class ConversationIdAgentEvent(AgentEventEnvelope):
    type: Literal["conversation_id"]
    data: ConversationIdEventData


class TokenAgentEvent(AgentEventEnvelope):
    type: Literal["token"]
    data: TokenEventData


class ToolCallAgentEvent(AgentEventEnvelope):
    type: Literal["tool_call"]
    data: ToolCallEventData


class ToolResultAgentEvent(AgentEventEnvelope):
    type: Literal["tool_result"]
    data: ToolResultEventData


class TitleAgentEvent(AgentEventEnvelope):
    type: Literal["title_generated"]
    data: TitleEventData


class DoneAgentEvent(AgentEventEnvelope):
    type: Literal["done"]
    data: DoneEventData


class ErrorAgentEvent(AgentEventEnvelope):
    type: Literal["error"]
    data: ErrorEventData


class AgentEvent(
    RootModel[
        Annotated[
            ConversationIdAgentEvent
            | TokenAgentEvent
            | ToolCallAgentEvent
            | ToolResultAgentEvent
            | TitleAgentEvent
            | DoneAgentEvent
            | ErrorAgentEvent,
            Field(discriminator="type"),
        ]
    ]
):
    """Discriminated SSE contract used by OpenAPI and generated clients."""
