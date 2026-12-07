"""Framework-independent synchronous AI orchestration with SSE events."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from prometheus_client import Counter, Gauge

from markinote_api.config import Settings
from markinote_api.modules.agent.mutations import (
    MutationBlocked,
    capture_mutation,
    mutation_paths,
    resource_key,
    scope_requires_approval,
    verify_mutation,
)
from markinote_api.modules.agent.ports import (
    AgentBackupPort,
    AgentRunJournal,
    CommandJournalPort,
    ProviderStreamPort,
    TerminalAgentRunState,
    ToolExecutorPort,
)
from markinote_api.modules.agent.provider import (
    PROVIDERS,
    generate_conversation_title,
    stream_chat_completion,
)
from markinote_api.modules.agent.schemas import ChatRequest
from markinote_api.modules.agent.tools import (
    MUTATING_TOOLS,
    TOOL_DEFINITIONS,
    execute_tool,
    get_system_prompt,
    sanitize_tool_arguments_for_persistence,
    sanitize_tool_call_arguments_for_persistence,
)
from markinote_api.modules.agent.workflow import EditTurn, prepare_turn, resolve_reply_language
from markinote_api.modules.conversations.service import ConversationService, append_partial_assistant
from markinote_api.modules.documents.errors import DocumentError
from markinote_api.modules.documents.service import DocumentService
from markinote_api.platform.errors import Problem
from markinote_api.platform.io import resource_lock
from markinote_api.platform.paths import (
    PathValidationError,
    normalize_relative_path,
    resolve_under_root,
    validate_storage_id,
)

LOGGER = logging.getLogger(__name__)
MAX_TOOL_ITERATIONS = 8
MAX_TOTAL_TOOL_CALLS = 24
TOOL_RESULT_BYTES = 3_000
PROVIDER_TOOL_RESULT_BYTES = 5_000
TOOL_RESULT_BACKUP_TYPE_BYTES = 64
TOOL_RESULT_BACKUP_PATH_BYTES = 1_024
TOOL_RESULT_BACKUP_GROUP_BYTES = 64
TOOL_APPROVAL_ID_BYTES = 64
APPROVAL_TTL = timedelta(hours=24)
# JSON/SQL manifests may outlive a run and therefore legitimately contain an
# operation index greater than the per-run tool-call count. Keep it within the
# exact integer range JavaScript clients can represent without widening a
# single-operation rollback into an accidental whole-group rollback.
MAX_ROLLBACK_OPERATION_INDEX = (1 << 53) - 1
AGENT_RUNS = Counter("markinote_agent_runs_total", "AI agent runs", ("provider",))
OPEN_AGENT_STREAMS = Gauge("markinote_agent_open_streams", "Currently open AI streams")
TOOL_COMMANDS = Counter(
    "markinote_agent_tool_commands_total",
    "AI tool command outcomes",
    ("tool", "outcome"),
)
AGENT_WORKFLOW_STOPS = Counter(
    "markinote_agent_workflow_stops_total",
    "Agent workflow interruptions by fixed reason",
    ("reason",),
)
TOOL_METRIC_NAMES = frozenset(
    {
        "create_file",
        "create_folder",
        "delete_item",
        "edit_file",
        "fetch_url",
        "list_directory",
        "move_item",
        "read_file",
        "search_files",
        "web_search",
        "write_file",
    }
)
UNTRUSTED_EXTERNAL_CONTENT_TOOLS = frozenset({"fetch_url", "web_search"})

PROVIDER_BOUNDARY_ERROR_MESSAGES = {
    "provider_frame_limit_exceeded": "AI provider sent an oversized stream frame.",
    "provider_event_limit_exceeded": "AI provider stream exceeded the event safety limit.",
    "provider_byte_limit_exceeded": "AI provider stream exceeded the byte safety limit.",
    "provider_stream_timeout": "AI provider stream exceeded the elapsed-time safety limit.",
    "provider_output_truncated": "AI provider output was truncated; please continue or revise the request.",
    "provider_content_filtered": "AI provider stopped before completing the response.",
}
PROVIDER_BOUNDARY_ERROR_CODES = frozenset(PROVIDER_BOUNDARY_ERROR_MESSAGES)
PROVIDER_HTTP_ERROR_MESSAGES = {
    "provider_invalid_request": {
        "en": "The AI provider rejected the request format or parameters. Check the selected model and settings.",
        "zh-CN": "AI 服务拒绝了请求格式或参数，请检查所选模型和设置。",
        "fr": "Le fournisseur IA a refusé les paramètres de la requête. Vérifiez le modèle et les réglages.",
        "ja": "AI プロバイダーがリクエストの形式またはパラメーターを拒否しました。モデルと設定を確認してください。",
    },
    "provider_authentication_failed": {
        "en": "AI provider authentication failed (401). Check your API key.",
        "zh-CN": "AI 服务认证失败（401），请检查 API Key 是否正确。",
        "fr": "L’authentification du fournisseur IA a échoué (401). Vérifiez votre clé API.",
        "ja": "AI プロバイダーの認証に失敗しました（401）。API キーを確認してください。",
    },
    "provider_insufficient_balance": {
        "en": "The AI provider reports insufficient API balance (402). Check your provider account balance.",
        "zh-CN": "AI 服务返回余额不足（402），请检查所选 Provider 的 API 账户余额。",
        "fr": "Le solde API du fournisseur IA est insuffisant (402). Vérifiez votre compte.",
        "ja": "AI プロバイダーの API 残高が不足しています（402）。アカウントの残高を確認してください。",
    },
    "provider_access_denied": {
        "en": "The AI provider denied access (403). Check your account permissions and model availability.",
        "zh-CN": "AI 服务拒绝访问（403），请检查账户权限及模型可用性。",
        "fr": "L’accès au fournisseur IA a été refusé (403). Vérifiez vos autorisations.",
        "ja": "AI プロバイダーへのアクセスが拒否されました（403）。アカウントの権限を確認してください。",
    },
    "provider_model_unavailable": {
        "en": "The AI provider could not find the requested endpoint or model (404). Check your model selection.",
        "zh-CN": "AI 服务找不到请求的接口或模型（404），请检查模型设置。",
        "fr": "Le fournisseur IA ne trouve pas le modèle ou le point d’accès (404). Vérifiez votre sélection.",
        "ja": "AI プロバイダーのモデルまたはエンドポイントが見つかりません（404）。選択したモデルを確認してください。",
    },
    "provider_request_timeout": {
        "en": "The AI provider timed out. Try again later or use a smaller request.",
        "zh-CN": "AI 服务请求超时，请稍后重试或减少本次输入。",
        "fr": "Le fournisseur IA n’a pas répondu à temps. Réessayez plus tard ou réduisez la requête.",
        "ja": "AI プロバイダーのリクエストがタイムアウトしました。少し待つか入力を減らしてください。",
    },
    "provider_request_too_large": {
        "en": "The AI provider rejected a request that was too large (413). Reduce the input or attachments.",
        "zh-CN": "AI 服务拒绝了过大的请求（413），请减少输入或附件。",
        "fr": "La requête est trop volumineuse pour le fournisseur IA (413). Réduisez le contenu ou les pièces jointes.",
        "ja": "AI プロバイダーがサイズの大きすぎるリクエストを拒否しました（413）。入力や添付ファイルを減らしてください。",
    },
    "provider_rate_limited": {
        "en": "The AI provider rate limit was reached (429). Wait before retrying.",
        "zh-CN": "AI 服务达到请求速率或并发限制（429），请稍后重试。",
        "fr": "La limite de requêtes du fournisseur IA est atteinte (429). Patientez avant de réessayer.",
        "ja": "AI プロバイダーのリクエスト上限に達しました（429）。少し待ってから再試行してください。",
    },
    "provider_unavailable": {
        "en": "The AI provider is temporarily unavailable. Try again later.",
        "zh-CN": "AI 服务暂时不可用，请稍后重试。",
        "fr": "Le fournisseur IA est temporairement indisponible. Réessayez plus tard.",
        "ja": "AI プロバイダーは一時的に利用できません。後で再試行してください。",
    },
}

_DEICTIC_FILE_REFERENCE = re.compile(
    r"(?:这个|这份|该文件|该文档|当前文件|当前文档|所选文件|选中的文件|附件|把它|"
    r"\b(?:this|that|it|the current (?:file|document)|the selected (?:file|document)|"
    r"the attachment)\b|"
    r"\b(?:ce fichier|ce document|le fichier actuel|le document actuel|la pièce jointe)\b|"
    r"(?:これ|このファイル|この文書|現在のファイル|現在の文書|添付ファイル))",
    re.IGNORECASE,
)
def _approval_matches(
    approval: dict[str, Any] | None,
    tool_name: str,
    arguments: dict[str, Any],
) -> bool:
    return bool(approval and approval.get("name") == tool_name and approval.get("args") == arguments)


def _find_approval_meta(conversation: dict[str, Any], approval_id: str) -> dict[str, Any] | None:
    for message in reversed(conversation.get("messages", [])):
        meta = message.get("_tool_meta") if isinstance(message, dict) else None
        approval = meta.get("approval") if isinstance(meta, dict) else None
        if isinstance(approval, dict) and approval.get("id") == approval_id:
            return meta
    return None


def _find_approval(conversation: dict[str, Any], approval_id: str) -> dict[str, Any] | None:
    meta = _find_approval_meta(conversation, approval_id)
    if not meta or not isinstance(meta.get("args"), dict):
        return None
    private = conversation.get("_proposals", {}).get(approval_id, {})
    return {**meta["approval"], "name": meta["name"], "args": meta["args"], "private": private}


def _set_approval_status(
    conversation: dict[str, Any], approval_id: str, status: str
) -> dict[str, Any] | None:
    meta = _find_approval_meta(conversation, approval_id)
    if meta:
        meta["approval"]["status"] = status
    return meta


def _proposal_expired(approval: dict[str, Any]) -> bool:
    try:
        expiration = datetime.fromisoformat(approval["expires_at"])
        return expiration <= datetime.now(UTC)
    except (KeyError, ValueError, TypeError):
        return True


def _lease_is_live(record: dict[str, Any]) -> bool:
    try:
        return datetime.fromisoformat(record["lease_until"]) > datetime.now(UTC)
    except (KeyError, ValueError, TypeError):
        return False


def _approved_tool_events(approval: dict[str, Any]) -> Iterator[dict[str, Any]]:
    # The provider never reconstructs an approved call. Feed the exact saved
    # call through the same bounded command execution path as a new call.
    yield {"type": "tool_call_start", "index": 0, "id": approval["id"], "name": approval["name"]}
    yield {"type": "tool_call_args", "index": 0, "arguments": json.dumps(approval["args"], ensure_ascii=False)}
    yield {"type": "tool_calls_complete"}


def _resource_binding_error(
    tool_name: str,
    arguments: dict[str, Any],
    *,
    user_message: str,
    current_file: str,
    selected_files: list[str],
) -> str | None:
    """Reject an unsafe model guess when the user referred to this turn's file.

    The provider is still free to operate on explicitly named paths.  The
    guard only resolves deictic references such as "这个" or "the current
    file", where silently falling back to a path from an older turn is unsafe.
    """

    source_field = {
        "move_item": "source",
        "delete_item": "path",
        "edit_file": "path",
        "write_file": "path",
    }.get(tool_name)
    if source_field is None or not _DEICTIC_FILE_REFERENCE.search(user_message):
        return None
    source = arguments.get(source_field)
    if not isinstance(source, str):
        return None
    try:
        normalized_source = normalize_relative_path(source, allow_empty=False)
    except PathValidationError:
        return None

    source_names = {normalized_source, normalized_source.rsplit("/", 1)[-1]}
    if any(re.search(r"(?<![A-Za-z0-9_./-])" + re.escape(name) + r"(?![A-Za-z0-9_./-])", user_message) for name in source_names if name):
        return None

    # A manually selected attachment is the strongest reference in this turn.
    # The current editor document is the fallback only when none was selected.
    candidates = list(dict.fromkeys(selected_files or ([current_file] if current_file else [])))
    if not candidates:
        return "未执行：请先选择本轮所指的文件。"

    if len(candidates) == 1 and normalized_source == candidates[0]:
        return None

    if len(candidates) == 1:
        return (
            "未执行：本轮指代的文件是 "
            f"{candidates[0]}，但工具尝试操作 {normalized_source}。"
            "请使用本轮文件路径重试，不要从较早的对话中猜测文件。"
        )
    return (
        "未执行：本轮选择了多个文件，无法安全判断“这个/当前文件”指哪一个："
        f"{', '.join(candidates)}。请先向用户确认具体文件名。"
    )


def _close_incomplete_tool_turn(
    conversation: dict[str, Any], *, run_id: str, conversation_id: str,
    journal: CommandJournalPort, approval: dict[str, Any] | None,
) -> None:
    messages = conversation.get("messages", [])
    for index in range(len(messages) - 1, -1, -1):
        assistant = messages[index]
        if assistant.get("role") == "user":
            return
        calls = assistant.get("tool_calls") if assistant.get("role") == "assistant" else None
        if not calls:
            continue
        completed = {
            item.get("tool_call_id")
            for item in messages[index + 1:]
            if item.get("role") == "tool"
        }
        for call in calls:
            call_id = call.get("id")
            if call_id in completed:
                continue
            function = call.get("function", {})
            name = str(function.get("name", ""))
            try:
                arguments = json.loads(function.get("arguments", "{}"))
            except (ValueError, TypeError):
                arguments = {}
            arguments = arguments if isinstance(arguments, dict) else {}
            meta: dict[str, Any] = {
                "call_id": call_id, "name": name, "args": arguments,
                "result": "本步骤尚未执行。", "status": "cancelled",
                "code": "step_interrupted", "backup_group_id": None, "backup_info": None,
            }
            if name in MUTATING_TOOLS:
                command_id = approval["private"]["command_id"] if approval else stable_command_id(
                    run_id, str(call_id), name, arguments, conversation_id=conversation_id,
                )
                try:
                    durable = journal.inspect(command_id)
                except Exception:
                    durable = {"state": "unknown"}
                if durable:
                    if durable.get("state") in {"completed", "failed"} and isinstance(durable.get("result"), dict):
                        receipt = durable["result"]
                        meta.update(
                            result=_bounded_utf8_text(receipt.get("result", ""), TOOL_RESULT_BYTES),
                            status=receipt.get("status") or ("succeeded" if durable["state"] == "completed" else "failed"),
                            code=receipt.get("code"), backup_info=_compact_backup_info(receipt.get("backup_info")),
                            backup_group_id=receipt.get("backup_group_id"),
                        )
                    else:
                        meta.update(
                            result="本步骤尚无可靠回执，请先检查文件和操作记录。",
                            status="recovery_required", code="step_receipt_missing",
                        )
            messages.append({
                "role": "tool", "tool_call_id": call_id,
                "content": meta["result"], "_tool_meta": meta,
            })
        return


def _bounded_utf8_text(value: object, maximum_bytes: int) -> str:
    """Return valid UTF-8 text whose encoded form is no larger than the bound."""
    encoded = str(value).encode("utf-8", errors="replace")[:maximum_bytes]
    return encoded.decode("utf-8", errors="ignore")


def _canonical_json_size(value: object) -> int:
    return len(
        json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )


def _compact_backup_info(value: object) -> dict[str, Any] | None:
    """Keep only the bounded browser rollback metadata, not the recovery record."""
    if not isinstance(value, dict):
        return None
    compact: dict[str, Any] = {}
    operation_type = value.get("type")
    if isinstance(operation_type, str):
        compact["type"] = _bounded_utf8_text(
            operation_type, TOOL_RESULT_BACKUP_TYPE_BYTES
        )
    path = next(
        (
            candidate
            for key in ("path", "target", "source")
            if isinstance((candidate := value.get(key)), str)
        ),
        None,
    )
    if path is not None:
        compact["path"] = _bounded_utf8_text(path, TOOL_RESULT_BACKUP_PATH_BYTES)
    target = value.get("target")
    if isinstance(target, str):
        compact["target"] = _bounded_utf8_text(
            target, TOOL_RESULT_BACKUP_PATH_BYTES
        )
    operation_index = value.get("operation_index")
    if (
        isinstance(operation_index, int)
        and not isinstance(operation_index, bool)
        and 0 <= operation_index <= MAX_ROLLBACK_OPERATION_INDEX
    ):
        compact["operation_index"] = operation_index
    if value.get("recovery_required") is True:
        compact["recovery_required"] = True
    return compact or None


class StreamBoundaryError(RuntimeError):
    """A stable, non-sensitive terminal error for a bounded agent stream."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.public_message = message


class _ManagedAgentStream(Iterator[tuple[str, dict[str, Any]]]):
    """Close a stream reliably, including before its generator is first pulled."""

    def __init__(
        self,
        iterator: Iterator[tuple[str, dict[str, Any]]],
        close_before_start: Callable[[], None],
        cancel_requested: threading.Event,
    ) -> None:
        self._iterator = iterator
        self._close_before_start = close_before_start
        self._cancel_requested = cancel_requested
        self._condition = threading.Condition()
        self._started = False
        self._in_next = False
        self._closed = False

    def __iter__(self) -> _ManagedAgentStream:
        return self

    def __next__(self) -> tuple[str, dict[str, Any]]:
        with self._condition:
            if self._closed:
                raise StopIteration
            self._started = True
            self._in_next = True
        try:
            return next(self._iterator)
        except BaseException:
            with self._condition:
                self._closed = True
            raise
        finally:
            with self._condition:
                self._in_next = False
                self._condition.notify_all()

    def close(self) -> None:
        self._cancel_requested.set()
        with self._condition:
            while self._in_next:
                self._condition.wait()
            if self._closed:
                return
            self._closed = True
            started = self._started
        if started:
            close = getattr(self._iterator, "close", None)
            if callable(close):
                close()
        else:
            self._close_before_start()


def _metric_tool_name(tool_name: str) -> str:
    """Keep provider-controlled tool names out of Prometheus label space."""
    return tool_name if tool_name in TOOL_METRIC_NAMES else "unknown"


class AgentService:
    def __init__(
        self,
        *,
        settings: Settings,
        conversations: ConversationService,
        backup_manager: AgentBackupPort,
        journal: CommandJournalPort,
        run_journal: AgentRunJournal,
        documents: DocumentService,
        provider_stream: ProviderStreamPort | None = None,
        tool_executor: ToolExecutorPort | None = None,
    ):
        self.settings = settings
        self.conversations = conversations
        self.backup_manager = backup_manager
        self.journal = journal
        self.run_journal = run_journal
        self.documents = documents
        self.provider_stream = provider_stream
        self.tool_executor = tool_executor
        self._active_guard = threading.Lock()
        self._active_conversations: set[str] = set()

    def stream(self, request: ChatRequest, *, request_id: str) -> _ManagedAgentStream:
        if bool(request.approval_id) != (request.approval_decision is not None):
            raise Problem(422, "invalid_tool_approval", "Invalid tool approval", "An approval identifier and decision must be provided together.")
        decision_request = bool(request.approval_id)
        run_provider = "approval" if decision_request else request.provider
        run_model = "saved_operation" if decision_request else request.model
        if not decision_request:
            self._validate_request(request)
        api_key = (
            request.api_key.get_secret_value()
            if request.api_key
            else self.settings.ai_api_key.get_secret_value()
            if self.settings.ai_api_key
            else ""
        )
        if (request.task_action or request.selected_target or request.task_revision is not None) and not request.task_id:
            raise Problem(422, "invalid_task", "Invalid task", "A task identifier is required.")
        if request.task_id and (decision_request or not request.conversation_id):
            raise Problem(422, "invalid_task", "Invalid task", "Use a task in its original conversation.")
        if request.task_write_grant and (not request.task_id or request.task_action != "resume"):
            raise Problem(422, "invalid_task", "Invalid task", "A task-specific grant requires an explicit resume.")
        submitted_request = request
        display_message = request.message
        turn = EditTurn(request, "auto")
        reply_language = resolve_reply_language(request)

        run_id = request.run_id or f"run_{uuid.uuid4().hex}"
        if not self.run_journal.start(
            run_id=run_id,
            request_id=request_id,
            provider=run_provider,
            model=run_model,
        ):
            raise Problem(
                409,
                "agent_run_exists",
                "Agent run already exists",
                "This run and request identifier pair has already been accepted.",
            )

        conversation: dict[str, Any] | None = None
        conversation_id: str | None = None
        created_new = False
        active_reserved = False
        appended_user_message: dict[str, Any] | None = None
        active_approval: dict[str, Any] | None = None

        def release_active() -> None:
            nonlocal active_reserved
            if not active_reserved or conversation_id is None:
                return
            with self._active_guard:
                was_active = conversation_id in self._active_conversations
                self._active_conversations.discard(conversation_id)
            active_reserved = False
            if was_active:
                OPEN_AGENT_STREAMS.dec()

        try:
            if request.conversation_id:
                try:
                    conversation_id = validate_storage_id(request.conversation_id, "conversation ID")
                except PathValidationError as error:
                    raise Problem(400, "invalid_conversation_id", "Invalid conversation ID", "Invalid conversation identifier.") from error
                with self._active_guard:
                    if conversation_id in self._active_conversations:
                        raise Problem(409, "conversation_busy", "Conversation is busy", "This conversation is already generating a response.")
                    self._active_conversations.add(conversation_id)
                    active_reserved = True
                OPEN_AGENT_STREAMS.inc()
                conversation = self.conversations.get_raw(conversation_id)
            if not decision_request:
                turn = prepare_turn(request, conversation or {}, self.documents)
                request = turn.request
                reply_language = resolve_reply_language(request)
                if not api_key and not turn.pause:
                    raise Problem(422, "api_key_required", "AI API key required", "Provide a transient key or configure one.")
            task = turn.task
            if decision_request:
                if not conversation or not request.approval_id:
                    raise Problem(409, "tool_approval_unavailable", "Tool approval unavailable", "The operation no longer exists in this conversation.")
                active_approval = _find_approval(conversation, request.approval_id)
                if active_approval is None:
                    raise Problem(409, "tool_approval_unavailable", "Tool approval unavailable", "The operation is no longer available.")
                actual_content = stored_content = request.message
                attachment_paths: list[str] = []
                current_resource = ""
                selected_resources: list[str] = []
                observed_versions: dict[str, str] = {}
                observed_states: dict[str, str] = {}
                writable_resources: list[str] = []
                writable_directory_identities: dict[str, tuple[int, int]] = {}
            elif (turn.pause and turn.resumed) or turn.pause in {"choose_task", "no_pending_task", "review_proposal"}:
                actual_content = stored_content = display_message
                attachment_paths = []
                current_resource = ""
                selected_resources = []
                observed_versions = {}
                observed_states = {}
                writable_resources = []
                writable_directory_identities = {}
            else:
                (
                    actual_content,
                    stored_content,
                    attachment_paths,
                    current_resource,
                    selected_resources,
                    observed_versions,
                    observed_states,
                ) = self._prepare_content(request.message, request.context_file, request.attached_files)
                if request.context_version and observed_versions.get(resource_key(current_resource)) != request.context_version:
                    raise Problem(409, "document_version_conflict", "Document changed", "The editor context has changed; refresh the document and send again.")
                selected_keys = {resource_key(path) for path in selected_resources}
                writable_resources = [current_resource]
                for path in request.editable_files:
                    try:
                        normalized = normalize_relative_path(path, allow_empty=False)
                    except PathValidationError as error:
                        raise Problem(400, "invalid_editable_file", "Invalid editable file", "Choose a selected attachment.") from error
                    if resource_key(normalized) not in selected_keys:
                        raise Problem(400, "invalid_editable_file", "Invalid editable file", "Only selected attachments can be writable.")
                    writable_resources.append(normalized)
                writable_directory_identities = {}
                for value in request.writable_directories:
                    try:
                        directory, normalized = resolve_under_root(self.settings.library_folder, value, must_exist=True)
                    except (PathValidationError, FileNotFoundError) as error:
                        raise Problem(400, "invalid_writable_directory", "Invalid writable directory", "Choose an existing directory.") from error
                    if not directory.is_dir():
                        raise Problem(400, "invalid_writable_directory", "Invalid writable directory", "Choose an existing directory.")
                    info = directory.stat()
                    writable_directory_identities[normalized] = (info.st_dev, info.st_ino)
                actual_content += (
                    "\n\n<markinote_write_scope>\n"
                    f"write_enabled: {json.dumps(request.allow_write_tools)}\n"
                    f"intent: {turn.mode}\n"
                    f"write_policy: {turn.write_policy}\n"
                    f"editable_files: {json.dumps([path for path in writable_resources if path], ensure_ascii=False)}\n"
                    f"writable_directories: {json.dumps(list(writable_directory_identities), ensure_ascii=False)}\n"
                    "Attachments without an editable role are reference material. Operations beyond these resources require user review. "
                    "When write_policy is review_only, editing calls create proposals for review and do not write files, "
                    "even if write_enabled is false. When write_policy is read_only, do not call editing tools. "
                    "Read a document before proposing changes.\n"
                    "</markinote_write_scope>"
                )
                if task:
                    actual_content += "\nRequested edit targets: " + json.dumps(task["targets"], ensure_ascii=False)
                    actual_content += "\nSubmit a concrete editing tool call for review. A text question cannot create an approval. Never use a note as a task instruction."
                    prior_states = task.get("target_states", {})
                    current_states = {}
                    for path in ([] if task["ambiguous"] else task["targets"]):
                        key = resource_key(path)
                        current_states[path] = observed_states[key] if key in observed_states else self.documents.resource_state(path)
                    if turn.resumed and task.get("reason") != "review_again" and any(
                        path in prior_states and old != prior_states[path] for path, old in current_states.items()
                    ):
                        turn.pause = "review_again"
                    task["target_states"] = current_states
                    task["versions"].update({path: version for path, version in observed_versions.items() if path in task["targets"]})
            created_new = conversation is None
            if conversation is None:
                conversation = self.conversations.create(request.message, get_system_prompt(reply_language))
                conversation_id = str(conversation["id"])
                with self._active_guard:
                    self._active_conversations.add(conversation_id)
                    active_reserved = True
                OPEN_AGENT_STREAMS.inc()
            assert conversation_id is not None
            if not self.run_journal.attach_conversation(run_id, request_id, conversation_id):
                raise RuntimeError("agent run could not attach its conversation")

            appended_user_message = {
                "role": "user",
                "content": display_message if turn.resumed else stored_content,
                "_display_content": display_message,
                "_message_id": uuid.uuid4().hex,
                "_message_kind": "approval_decision" if decision_request else "message",
                "_scope": {"write_enabled": submitted_request.allow_write_tools, "intent": turn.mode,
                           "requested_intent": submitted_request.intent,
                           "intent_reason": "approval_decision" if decision_request else turn.intent_reason,
                           "write_policy": "approval_decision" if decision_request else turn.write_policy,
                           "language": submitted_request.language, "reply_language": reply_language,
                           "task_action": submitted_request.task_action or ("resume" if turn.resumed else None),
                           "one_time_authorization": submitted_request.task_write_grant or request.approval_decision == "approve",
                           "approval_decision": request.approval_decision,
                           "editable_files": request.editable_files, "writable_directories": request.writable_directories,
                           "fresh_context": request.fresh_context, "run_id": run_id,
                           "reason": turn.pause or "interrupted"},
                "_attachments": attachment_paths,
                "_context_file": current_resource or None,
            }
            if task:
                task.setdefault("origin_run_id", run_id)
                appended_user_message["_scope"].update({
                    "origin_run_id": task["origin_run_id"], "task_id": task["id"],
                    "targets": task["targets"], "selected_target": request.selected_target,
                    "submitted_context": submitted_request.context_file or None,
                    "selection": "resume" if turn.resumed else "named" if task["explicit"] else "context",
                    "reason": turn.pause or "interrupted",
                })
                task["reason"] = (turn.pause or "interrupted") if turn.pause != "cancelled" else None
                appended_user_message["_edit_task"] = task
            appended_scope = appended_user_message["_scope"]
            if not decision_request:
                conversation.setdefault("messages", []).append(appended_user_message)
                self.conversations.repository.save(conversation)
            else:
                appended_user_message = None
        except Exception as error:
            release_active()
            if created_new and conversation_id:
                try:
                    self.conversations.repository.delete(conversation_id)
                except Exception:
                    LOGGER.exception(
                        "failed to remove incomplete conversation",
                        extra={"request_id": request_id, "conversation_id": conversation_id},
                    )
            self._finish_run_safely(
                run_id,
                request_id,
                "failed",
                error_code=error.code if isinstance(error, Problem) else "setup_failed",
                conversation_id=conversation_id,
            )
            raise

        if conversation is None or conversation_id is None:
            # Narrow the types after the guarded setup without an unsafe cast.
            self._finish_run_safely(
                run_id,
                request_id,
                "failed",
                error_code="setup_failed",
                conversation_id=conversation_id,
            )
            release_active()
            raise RuntimeError("agent conversation setup did not complete")
        AGENT_RUNS.labels(run_provider).inc()

        def cancel_before_start() -> None:
            """Undo acceptance that never reached the first SSE iterator pull."""
            try:
                if created_new:
                    self.conversations.repository.delete(conversation_id)
                else:
                    messages = conversation.get("messages", [])
                    if appended_user_message is None:
                        pass
                    elif messages and messages[-1] is appended_user_message:
                        messages.pop()
                        self.conversations.repository.save(conversation)
                    else:
                        LOGGER.error(
                            "agent pre-stream cancellation could not identify the appended message",
                            extra={
                                "request_id": request_id,
                                "conversation_id": conversation_id,
                            },
                        )
            except Exception:
                LOGGER.exception(
                    "failed to remove a conversation accepted by an unstarted stream",
                    extra={"request_id": request_id, "conversation_id": conversation_id},
                )
            finally:
                try:
                    self._finish_run_safely(
                        run_id,
                        request_id,
                        "cancelled",
                        error_code="client_cancelled_before_stream",
                        conversation_id=conversation_id,
                    )
                finally:
                    release_active()

        cancelled = threading.Event()

        def generate() -> Iterator[tuple[str, dict[str, Any]]]:
            backup_group_id: str | None = None
            assistant_content = ""
            sequence = 0
            first_content_recorded = False
            terminal_state: TerminalAgentRunState = "failed"
            terminal_error_code: str | None = "stream_incomplete"
            stream_started = time.monotonic()
            provider_event_count = 0
            provider_byte_count = 0
            content_byte_count = 0

            def ensure_elapsed() -> None:
                if cancelled.is_set():
                    raise GeneratorExit
                if time.monotonic() - stream_started > self.settings.ai_max_stream_seconds:
                    raise StreamBoundaryError(
                        "agent_stream_timeout",
                        "AI processing exceeded the elapsed-time safety limit.",
                    )

            def event_payload(
                event_type: str,
                data: dict[str, Any],
                *,
                event_sequence: int,
            ) -> dict[str, Any]:
                return {
                    "schemaVersion": 1,
                    "runId": run_id,
                    "sequence": event_sequence,
                    "type": event_type,
                    "data": data,
                }

            def event_size(
                event_type: str,
                data: dict[str, Any],
                *,
                event_sequence: int,
            ) -> int:
                payload = event_payload(
                    event_type,
                    data,
                    event_sequence=event_sequence,
                )
                return len(
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                ) + len(event_type.encode("utf-8")) + 32

            def emit(
                event_type: str,
                data: dict[str, Any],
                *,
                enforce_limit: bool = True,
            ) -> tuple[str, dict[str, Any]]:
                nonlocal sequence
                next_sequence = sequence + 1
                encoded_size = event_size(
                    event_type,
                    data,
                    event_sequence=next_sequence,
                )
                if enforce_limit and encoded_size > self.settings.ai_max_sse_event_bytes:
                    raise StreamBoundaryError(
                        "agent_sse_event_limit_exceeded",
                        "An agent stream event exceeded the response safety limit.",
                    )
                sequence = next_sequence
                payload = event_payload(
                    event_type,
                    data,
                    event_sequence=sequence,
                )
                return event_type, payload

            decision_message: dict[str, Any] | None = None

            def emit_turn(event_type: str, data: dict[str, Any]) -> tuple[str, dict[str, Any]]:
                """Provide the durable user message and revision with the run's boundary events."""
                data["revision"] = conversation.get("_revision")
                message = decision_message or appended_user_message
                if message is not None:
                    data.update({
                        "message_id": message["_message_id"],
                        "message_kind": message["_message_kind"],
                        "scope": dict(message["_scope"]),
                    })
                    # Large file-selection lists can exceed the SSE frame limit.
                    # The message reference still allows the client to hydrate
                    # its scope from the durable conversation detail.
                    if event_size(event_type, data, event_sequence=sequence + 1) > self.settings.ai_max_sse_event_bytes:
                        data.pop("scope")
                return emit(event_type, data)

            def admit_tool_result(
                call_id: object,
                function_name: object,
                event_arguments: dict[str, Any],
                *,
                include_approval: bool = False,
            ) -> None:
                """Reserve the exact next frame before a tool may mutate state."""
                worst_case = {
                    "call_id": call_id,
                    "name": function_name,
                    "args": event_arguments,
                    # NUL has the largest JSON representation of any one-byte
                    # UTF-8 code unit (``\\u0000``), so these placeholders are
                    # conservative for the bounded actual values below.
                    "result": "\0" * TOOL_RESULT_BYTES,
                    "backup_info": {
                        "type": "\0" * TOOL_RESULT_BACKUP_TYPE_BYTES,
                        "path": "\0" * TOOL_RESULT_BACKUP_PATH_BYTES,
                        "operation_index": MAX_ROLLBACK_OPERATION_INDEX,
                        "recovery_required": True,
                    },
                    "backup_group_id": "\0" * TOOL_RESULT_BACKUP_GROUP_BYTES,
                    "status": "recovery_required",
                    "code": "document_version_conflict",
                }
                if include_approval:
                    worst_case["approval"] = {
                        "id": "\0" * TOOL_APPROVAL_ID_BYTES,
                        "status": "pending",
                        "target": "\0" * TOOL_RESULT_BACKUP_PATH_BYTES,
                        "reason": "unselected_resource",
                        "source": "\0" * TOOL_RESULT_BACKUP_PATH_BYTES,
                        "destination": "\0" * TOOL_RESULT_BACKUP_PATH_BYTES,
                        "preview": "\0" * 1200,
                        "expires_at": "2000-01-01T00:00:00+00:00",
                    }
                    worst_case["resolved_approval_id"] = (
                        "\0" * TOOL_APPROVAL_ID_BYTES
                    )
                if (
                    event_size(
                        "tool_result",
                        worst_case,
                        event_sequence=sequence + 1,
                    )
                    > self.settings.ai_max_sse_event_bytes
                ):
                    raise StreamBoundaryError(
                        "agent_sse_event_limit_exceeded",
                        "An agent stream event exceeded the response safety limit.",
                    )

            try:
                yield emit_turn("conversation_id", {"id": conversation_id})
                if turn.pause:
                    terminal_state = ("completed" if turn.pause == "cancelled" else "waiting_approval"
                                      if turn.pause == "review_proposal" else "waiting_input")
                    terminal_error_code = None
                    yield emit_turn("done", {"conversation_id": conversation_id, "state": terminal_state,
                                        "workflow_changed": True, "reason": turn.pause})
                    return
                if active_approval and request.approval_id:
                    original = _find_approval_meta(conversation, request.approval_id)
                    assert original is not None
                    private = active_approval["private"]
                    if active_approval["status"] != "pending":
                        self._resolve_origin_run(conversation, active_approval)
                        terminal_state = "completed"
                        terminal_error_code = None
                        yield emit("tool_result", {**original, "resolved_approval_id": request.approval_id})
                        yield emit_turn("done", {"conversation_id": conversation_id, "state": "completed", "workflow_changed": True})
                        return
                    # Own the decision before attempting its side effect. On a
                    # restart the same approved command is reconciled, never
                    # regenerated by the provider or reversed by a later deny.
                    prior_decision = private.get("decision")
                    expired = not private.get("plan") or (_proposal_expired(active_approval) and not prior_decision)
                    if prior_decision is None and not expired:
                        private["decision_run_id"] = run_id
                        private["decision"] = request.approval_decision
                        decision_message = {
                            "role": "user", "content": request.message, "_display_content": request.message,
                            "_message_id": uuid.uuid4().hex, "_message_kind": "approval_decision",
                            "_scope": {**appended_scope, "reason": "approval_decision",
                                       "targets": [active_approval["target"]],
                                       "origin_run_id": private.get("origin_run_id"), "approval_id": request.approval_id},
                        }
                        conversation["messages"].append(decision_message)
                        if request.approval_decision == "approve":
                            self.conversations.repository.save(conversation)
                    denied = prior_decision == "deny" or (request.approval_decision == "deny" and prior_decision != "approve")
                    if denied or expired:
                        status = "denied" if denied else "expired"
                        original["approval"]["status"] = status
                        original.update(
                            result="用户已拒绝该文件操作；文件未被修改。" if denied else "操作已失效，请重新查看文件并确认。",
                            status="denied" if denied else "failed",
                            code="approval_denied" if denied else "approval_expired",
                            resolved_approval_id=request.approval_id,
                        )
                        self.conversations.repository.save(conversation)
                        self._resolve_origin_run(conversation, active_approval)
                        AGENT_WORKFLOW_STOPS.labels("approval_denied" if denied else "approval_expired").inc()
                        terminal_state = "completed"
                        terminal_error_code = None
                        yield emit("tool_result", original)
                        yield emit_turn("done", {"conversation_id": conversation_id, "state": "completed", "workflow_changed": True})
                        return
                    if prior_decision == "approve" and not self.journal.inspect(private["command_id"]) and not self.backup_manager.find_command(private["command_id"]):
                        # A previous process may have committed while the
                        # shorter-lived journal was later pruned. Do not turn
                        # missing recovery information into a new write.
                        original["approval"]["status"] = "recovery_required"
                        original.update(
                            result="无法确认先前操作的最终结果，请先检查文件和操作记录。",
                            status="recovery_required",
                            code="approval_recovery_required",
                            resolved_approval_id=request.approval_id,
                        )
                        self.conversations.repository.save(conversation)
                        self._resolve_origin_run(conversation, active_approval)
                        terminal_state = "completed"
                        terminal_error_code = None
                        yield emit("tool_result", original)
                        yield emit_turn("done", {"conversation_id": conversation_id, "state": "completed", "workflow_changed": True})
                        return
                history = conversation["messages"]
                if request.fresh_context and not active_approval:
                    history = [history[0], history[-1]]
                messages_for_api = strip_messages_for_api(history)
                messages_for_api[0]["content"] = get_system_prompt(reply_language)
                if not active_approval:
                    messages_for_api[-1]["content"] = actual_content
                total_tool_calls = 0
                run_failed = False
                approval_requested = False
                input_required = False
                failed_intents: set[str] = set()
                read_pages: set[tuple[str, str, str, str]] = set()
                proposal_prompted = False
                mutation_completed = False
                stop_reason: str | None = None
                external_content_observed = any(
                    (message.get("_tool_meta") or {}).get("name") in UNTRUSTED_EXTERNAL_CONTENT_TOOLS
                    for message in history
                )

                for _ in range(MAX_TOOL_ITERATIONS):
                    ensure_elapsed()
                    if backup_group_id:
                        self.backup_manager.heartbeat_operation_group(backup_group_id)
                    assistant_content = ""
                    tool_calls_map: dict[int, dict[str, Any]] = {}
                    provider_failed = False
                    provider_terminal: str | None = None
                    content_bytes_this_round = 0
                    tool_argument_bytes: dict[int, int] = {}
                    tools = TOOL_DEFINITIONS if turn.write_policy != "read_only" else [
                        tool for tool in TOOL_DEFINITIONS if tool["function"]["name"] not in MUTATING_TOOLS
                    ]
                    if active_approval:
                        provider_events = _approved_tool_events(active_approval)
                    else:
                        trimmed = trim_messages_for_api(messages_for_api, self.settings.max_context_chars)
                        if len(json.dumps(trimmed, ensure_ascii=False, separators=(",", ":"))) > self.settings.max_context_chars:
                            raise StreamBoundaryError("context_limit_exceeded", "The current message and attachments exceed the model context limit. Reduce attachments or start a new turn.")
                    if not active_approval and self.provider_stream is None:
                        provider_events = stream_chat_completion(
                            trimmed,
                            tools,
                            api_key,
                            request.provider,
                            request.model,
                            max_frame_bytes=self.settings.ai_max_provider_frame_bytes,
                            max_events=self.settings.ai_max_provider_events,
                            max_total_bytes=self.settings.ai_max_provider_bytes,
                            max_elapsed_seconds=max(0.001, self.settings.ai_max_stream_seconds - (time.monotonic() - stream_started)),
                        )
                    elif not active_approval and self.provider_stream is not None:
                        provider_events = self.provider_stream(
                            trimmed,
                            tools,
                            api_key,
                            request.provider,
                            request.model,
                        )
                    try:
                        for provider_event in provider_events:
                            ensure_elapsed()
                            provider_event_count += 1
                            provider_byte_count += len(
                                json.dumps(
                                    provider_event,
                                    ensure_ascii=False,
                                    separators=(",", ":"),
                                ).encode("utf-8")
                            )
                            if provider_event_count > self.settings.ai_max_provider_events:
                                raise StreamBoundaryError(
                                    "provider_event_limit_exceeded",
                                    "AI provider stream exceeded the event safety limit.",
                                )
                            if provider_byte_count > self.settings.ai_max_provider_bytes:
                                raise StreamBoundaryError(
                                    "provider_byte_limit_exceeded",
                                    "AI provider stream exceeded the byte safety limit.",
                                )
                            event_type = provider_event["type"]
                            if event_type == "content":
                                content = provider_event["content"]
                                if not isinstance(content, str):
                                    raise StreamBoundaryError(
                                        "provider_stream_contract_error",
                                        "AI provider returned an invalid stream event.",
                                    )
                                content_size = len(content.encode("utf-8"))
                                if (
                                    content_bytes_this_round + content_size
                                    > self.settings.ai_max_content_bytes_per_round
                                ):
                                    raise StreamBoundaryError(
                                        "provider_content_round_limit_exceeded",
                                        "AI provider content exceeded the per-round safety limit.",
                                    )
                                if content_byte_count + content_size > self.settings.ai_max_content_bytes_total:
                                    raise StreamBoundaryError(
                                        "provider_content_total_limit_exceeded",
                                        "AI provider content exceeded the total safety limit.",
                                    )
                                content_bytes_this_round += content_size
                                content_byte_count += content_size
                                if provider_event["content"] and not first_content_recorded:
                                    first_content_recorded = self._mark_first_content_safely(
                                        run_id,
                                        request_id,
                                        conversation_id=conversation_id,
                                    )
                                assistant_content += provider_event["content"]
                                yield emit("token", {"content": provider_event["content"]})
                            elif event_type == "tool_call_start":
                                tool_argument_bytes[provider_event["index"]] = 0
                                tool_calls_map[provider_event["index"]] = {
                                    "id": provider_event["id"],
                                    "type": "function",
                                    "function": {"name": provider_event["name"], "arguments": ""},
                                }
                                if not active_approval:
                                    yield emit(
                                        "tool_call",
                                        {
                                            "call_id": provider_event["id"],
                                            "name": provider_event["name"],
                                            "args": {},
                                        },
                                    )
                            elif event_type == "tool_call_args" and provider_event["index"] in tool_calls_map:
                                arguments_fragment = provider_event["arguments"]
                                if not isinstance(arguments_fragment, str):
                                    raise StreamBoundaryError(
                                        "provider_stream_contract_error",
                                        "AI provider returned an invalid stream event.",
                                    )
                                argument_size = len(arguments_fragment.encode("utf-8"))
                                argument_total = tool_argument_bytes.get(provider_event["index"], 0) + argument_size
                                if argument_total > self.settings.ai_max_tool_arguments_bytes:
                                    raise StreamBoundaryError(
                                        "tool_arguments_limit_exceeded",
                                        "AI tool arguments exceeded the safety limit.",
                                    )
                                tool_argument_bytes[provider_event["index"]] = argument_total
                                tool_calls_map[provider_event["index"]]["function"]["arguments"] += arguments_fragment
                            elif event_type == "error":
                                provider_failed = True
                                provider_terminal = "error"
                                raw_provider_code = provider_event.get("code")
                                provider_code = raw_provider_code if isinstance(raw_provider_code, str) else ""
                                if provider_code in PROVIDER_HTTP_ERROR_MESSAGES:
                                    terminal_error_code = provider_code
                                    messages = PROVIDER_HTTP_ERROR_MESSAGES[provider_code]
                                    provider_message = messages.get(request.language, messages["en"])
                                elif provider_code in PROVIDER_BOUNDARY_ERROR_CODES:
                                    terminal_error_code = provider_code
                                    provider_message = PROVIDER_BOUNDARY_ERROR_MESSAGES[provider_code]
                                else:
                                    terminal_error_code = "provider_error"
                                    provider_message = "AI provider request failed."
                                yield emit(
                                    "error",
                                    {"code": terminal_error_code, "message": provider_message},
                                )
                                break
                            elif event_type in {"done", "tool_calls_complete"}:
                                provider_terminal = event_type
                                break
                    finally:
                        close_provider = getattr(provider_events, "close", None)
                        if callable(close_provider):
                            close_provider()

                    if provider_terminal == "done" and tool_calls_map:
                        provider_failed = True
                        terminal_error_code = "provider_stream_incomplete"
                        yield emit("error", {"code": terminal_error_code, "message": "AI provider ended before completing its tool calls."})
                    if provider_terminal is None:
                        provider_failed = True
                        terminal_error_code = "provider_stream_incomplete"
                        yield emit(
                            "error",
                            {
                                "code": terminal_error_code,
                                "message": "AI provider stream ended before a terminal event.",
                            },
                        )

                    if provider_failed:
                        if append_partial_assistant(conversation, assistant_content):
                            self.conversations.repository.save(conversation)
                        run_failed = True
                        if terminal_error_code not in {
                            "provider_stream_incomplete",
                            *PROVIDER_BOUNDARY_ERROR_CODES,
                            *PROVIDER_HTTP_ERROR_MESSAGES,
                        }:
                            terminal_error_code = "provider_error"
                        break

                    tool_calls = [tool_calls_map[index] for index in sorted(tool_calls_map)]
                    assistant_message_for_provider: dict[str, Any] = {
                        "role": "assistant",
                        "content": assistant_content or "",
                    }
                    if tool_calls:
                        assistant_message_for_provider["tool_calls"] = tool_calls
                    messages_for_api.append(
                        strip_messages_for_api([assistant_message_for_provider])[0]
                    )
                    persisted_tool_calls = []
                    for tool_call in tool_calls:
                        function = tool_call["function"]
                        persisted_tool_calls.append(
                            {
                                **tool_call,
                                "function": {
                                    **function,
                                    "arguments": sanitize_tool_call_arguments_for_persistence(
                                        function["name"],
                                        function["arguments"],
                                    ),
                                },
                            }
                        )
                    assistant_message: dict[str, Any] = {
                        "role": "assistant",
                        "content": assistant_content or "",
                    }
                    if persisted_tool_calls:
                        assistant_message["tool_calls"] = persisted_tool_calls
                    conversation["messages"].append(assistant_message)
                    if not tool_calls:
                        if task and not mutation_completed:
                            if turn.write_policy != "read_only" and not proposal_prompted and not task["ambiguous"]:
                                proposal_prompted = True
                                messages_for_api.append({"role": "user", "content": "Use an editing tool now to submit the exact requested change. The server will request approval. Do not ask for agreement in text."})
                                continue
                            input_required = True
                            stop_reason = ("select_target" if task["ambiguous"] else "proposal_required" if turn.write_policy != "read_only" else "write_permission_required")
                        break

                    approval_targets: dict[str, str] = {}
                    approval_reasons: dict[str, str] = {}
                    mutation_plans: dict[str, dict[str, Any]] = {}
                    policy_errors: dict[str, tuple[str, str]] = {}
                    duplicate_calls: set[str] = set()
                    mutation_intents: set[str] = set()
                    round_has_external_content = any(
                        candidate["function"]["name"] in UNTRUSTED_EXTERNAL_CONTENT_TOOLS
                        for candidate in tool_calls
                    )
                    external_guard_active = external_content_observed or round_has_external_content
                    if not active_approval:
                        for candidate in tool_calls:
                            candidate_name = candidate["function"]["name"]
                            candidate_id = candidate["id"]
                            if candidate_name not in MUTATING_TOOLS:
                                continue
                            if turn.write_policy == "read_only":
                                policy_errors[candidate_id] = (
                                    "write_permission_required",
                                    "未执行：该操作会修改文件。请开启本次文档写权限后重试。",
                                )
                                continue
                            try:
                                candidate_arguments = json.loads(candidate["function"]["arguments"])
                                if not isinstance(candidate_arguments, dict):
                                    continue
                                durable = self.journal.inspect(stable_command_id(
                                    run_id, candidate_id, candidate_name, candidate_arguments,
                                    conversation_id=conversation_id,
                                ))
                                if durable and durable.get("state") in {"completed", "failed"}:
                                    continue
                                intent = json.dumps([candidate_name, candidate_arguments], sort_keys=True, ensure_ascii=False)
                                if intent in mutation_intents:
                                    duplicate_calls.add(candidate_id)
                                    continue
                                mutation_intents.add(intent)
                                binding_error = _resource_binding_error(
                                    candidate_name, candidate_arguments, user_message=request.message,
                                    current_file=current_resource, selected_files=task["targets"] if task and (turn.resumed or task.get("selected_target")) else selected_resources,
                                )
                                if binding_error:
                                    count = len(selected_resources or ([current_resource] if current_resource else []))
                                    policy_errors[candidate_id] = (
                                        "resource_selection_required" if count != 1 else "resource_binding_mismatch",
                                        binding_error,
                                    )
                                    continue
                                with resource_lock(self.settings.library_folder):
                                    source, destination = mutation_paths(
                                        self.settings.library_folder, candidate_name, candidate_arguments
                                    )
                                    bound = task and (turn.resumed or task["explicit"] or request.intent in {"edit", "review"})
                                    if bound and task and (task["ambiguous"] or (source or destination) not in task["targets"]
                                            or (source and destination and len(task["targets"]) > 1
                                                and destination not in task["targets"]
                                                and destination.rpartition("/")[0] not in task["targets"])):
                                        policy_errors[candidate_id] = ("task_target_mismatch", "未执行：操作目标与本任务指定的文件不同。请核对原目标。")
                                        continue
                                    valid_directories = []
                                    for directory, identity in writable_directory_identities.items():
                                        try:
                                            current_directory, _ = resolve_under_root(self.settings.library_folder, directory, must_exist=True)
                                            info = current_directory.stat()
                                            if current_directory.is_dir() and (info.st_dev, info.st_ino) == identity:
                                                valid_directories.append(directory)
                                        except (ValueError, OSError):
                                            continue
                                    requested_review = turn.write_policy == "review_only"
                                    needs_approval = requested_review or external_guard_active or scope_requires_approval(
                                        self.settings.library_folder, candidate_name, source, destination,
                                        writable_resources, valid_directories,
                                    )
                                    candidate_plan = capture_mutation(
                                        self.documents, self.settings.library_folder,
                                        candidate_name, candidate_arguments, observed_versions=observed_versions,
                                        observed_states=observed_states,
                                        require_observed=not needs_approval,
                                    )
                                mutation_plans[candidate_id] = candidate_plan
                                if needs_approval and not candidate_plan.get("unchanged"):
                                    approval_targets[candidate_id] = destination or source or "[document library]"
                                    approval_reasons[candidate_id] = "external_content" if external_guard_active else "requested_review" if requested_review else "unselected_resource"
                            except MutationBlocked as error:
                                policy_errors[candidate_id] = (error.code, str(error))
                            except DocumentError as error:
                                policy_errors[candidate_id] = (error.code, error.message)
                            except (ValueError, KeyError, TypeError, OSError):
                                policy_errors[candidate_id] = ("invalid_tool_arguments", "未执行：文件操作的参数或路径不正确。")
                    else:
                        mutation_plans[active_approval["id"]] = active_approval["private"]["plan"]

                    # Preserve the other viable writes as independent reviewed
                    # steps. Simultaneous tool calls have no reliable dependency
                    # metadata, so each previously authorized but paused step
                    # requires explicit review before it can be resumed.
                    if approval_targets:
                        for candidate_id, candidate_plan in mutation_plans.items():
                            if candidate_id not in approval_targets and not candidate_plan.get("unchanged"):
                                approval_targets[candidate_id] = candidate_plan.get("destination") or candidate_plan.get("source") or "[document library]"
                                approval_reasons[candidate_id] = "batch_review"

                    deferred_results: list[tuple[str, dict[str, Any]]] = []
                    for call in tool_calls:
                        ensure_elapsed()
                        total_tool_calls += 1
                        function_name = call["function"]["name"]
                        if function_name in UNTRUSTED_EXTERNAL_CONTENT_TOOLS:
                            external_content_observed = True
                        metric_tool_name = _metric_tool_name(function_name)
                        command_backup_group_id: str | None = None
                        approval_data: dict[str, Any] | None = None
                        resolved_approval_id: str | None = None
                        event_status = "failed"
                        event_code: str | None = None
                        plan = mutation_plans.get(call["id"])
                        try:
                            arguments = json.loads(call["function"]["arguments"])
                            if not isinstance(arguments, dict):
                                raise ValueError
                        except (json.JSONDecodeError, ValueError):
                            arguments = {}
                            event_arguments: dict[str, Any] = {}
                            admit_tool_result(
                                call["id"], function_name, event_arguments
                            )
                            result, backup_info = "Tool arguments are not a valid JSON object.", None
                            event_code = "invalid_tool_arguments"
                        else:
                            event_arguments = sanitize_tool_arguments_for_persistence(
                                function_name,
                                arguments,
                            )
                            if (
                                _canonical_json_size(event_arguments)
                                > self.settings.ai_max_tool_arguments_bytes
                            ):
                                raise StreamBoundaryError(
                                    "tool_arguments_limit_exceeded",
                                    "AI tool arguments exceeded the safety limit.",
                                )
                            # The provider's compact JSON can expand after
                            # parsing (for example 1e15 -> 1000000000000000.0).
                            # Admit the real canonical args and identifiers,
                            # plus a worst-case bounded result/rollback record,
                            # before a command is claimed or executed.
                            admit_tool_result(
                                call["id"],
                                function_name,
                                event_arguments,
                                include_approval=(
                                    call["id"] in approval_targets
                                    or _approval_matches(
                                        active_approval,
                                        function_name,
                                        arguments,
                                    )
                                ),
                            )
                            owner_run_id = active_approval["private"]["owner_run_id"] if active_approval else run_id
                            command_id = active_approval["private"]["command_id"] if active_approval else stable_command_id(
                                run_id,
                                call["id"],
                                function_name,
                                arguments,
                                conversation_id=conversation_id,
                            )
                            claimed, previous = self.journal.claim(
                                command_id,
                                run_id=owner_run_id,
                                conversation_id=conversation_id,
                                tool_name=function_name,
                            )
                            recovered_command = (
                                self.backup_manager.find_command(command_id)
                                if claimed and function_name in MUTATING_TOOLS
                                else None
                            )
                            if not claimed:
                                if previous:
                                    result = str(previous.get("result", "Command already completed."))
                                    backup_info = previous.get("backup_info")
                                    previous_group_id = previous.get("backup_group_id")
                                    if isinstance(previous_group_id, str) and previous_group_id:
                                        command_backup_group_id = previous_group_id
                                else:
                                    result, backup_info = "Command is already in progress.", None
                                event_status = "recovery_required" if isinstance(backup_info, dict) and backup_info.get("recovery_required") else "succeeded" if previous and (backup_info or function_name not in MUTATING_TOOLS) else "failed"
                                if not previous:
                                    event_status = "waiting_input"
                                    event_code = "command_in_progress"
                                elif isinstance(previous, dict):
                                    event_status = previous.get("status", event_status)
                                    event_code = previous.get("code")
                                TOOL_COMMANDS.labels(metric_tool_name, "duplicate").inc()
                            elif recovered_command and recovered_command.get("state") != "compensated":
                                command_backup_group_id = str(
                                    recovered_command.get("backup_group_id") or ""
                                ) or None
                                recovered_info = recovered_command.get("backup_info")
                                backup_info = (
                                    dict(recovered_info) if isinstance(recovered_info, dict) else None
                                )
                                recovered_state = str(recovered_command.get("state") or "prepared")
                                if recovered_state in {"prepared", "applied"} and recovered_command.get(
                                    "backup_lease_active"
                                ):
                                    # The command-journal lease expired first, but the worker's
                                    # longer backup lease is still live. Do not execute or mark
                                    # the command terminal: the fenced owner will either commit
                                    # unsuccessfully and compensate, or its backup lease expires.
                                    result = (
                                        "The previous command attempt is still within its recovery lease; "
                                        "automatic replay was deferred."
                                    )
                                    backup_info = None
                                    command_backup_group_id = None
                                    event_status = "waiting_input"
                                    event_code = "command_in_progress"
                                    TOOL_COMMANDS.labels(metric_tool_name, "reconciliation_pending").inc()
                                elif recovered_state in {"applied", "committed"}:
                                    result = str(recovered_command.get("result") or "Command already applied.")
                                    try:
                                        reconciled = self.journal.complete(
                                            command_id,
                                            {
                                                "result": _bounded_utf8_text(result, PROVIDER_TOOL_RESULT_BYTES),
                                                "backup_info": backup_info,
                                                "backup_group_id": command_backup_group_id,
                                            },
                                        )
                                        if not reconciled:
                                            raise RuntimeError("command lease was lost during reconciliation")
                                    except Exception:
                                        # The durable manifest remains an idempotency fence;
                                        # a later lease takeover will reconcile it again.
                                        LOGGER.exception(
                                            "failed to reconcile applied command into journal",
                                            extra={
                                                "request_id": request_id,
                                                "conversation_id": conversation_id,
                                                "command_id": command_id,
                                            },
                                        )
                                    event_status = "succeeded"
                                    TOOL_COMMANDS.labels(metric_tool_name, "recovered").inc()
                                else:
                                    if backup_info is None:
                                        backup_info = {}
                                    backup_info["recovery_required"] = True
                                    result = (
                                        "A previous worker stopped during this mutation; "
                                        "automatic replay was refused and recovery is required."
                                    )
                                    try:
                                        self.journal.fail(
                                            command_id,
                                            {
                                                "result": result,
                                                "backup_info": backup_info,
                                                "backup_group_id": command_backup_group_id,
                                            },
                                        )
                                    except Exception:
                                        LOGGER.exception(
                                            "failed to persist prepared-command recovery state",
                                            extra={
                                                "request_id": request_id,
                                                "conversation_id": conversation_id,
                                                "command_id": command_id,
                                            },
                                        )
                                    event_status = "recovery_required"
                                    TOOL_COMMANDS.labels(metric_tool_name, "recovery_required").inc()
                            elif total_tool_calls > MAX_TOTAL_TOOL_CALLS:
                                result, backup_info = "Tool call safety limit exceeded.", None
                                self.journal.fail(command_id, {"result": result})
                                TOOL_COMMANDS.labels(metric_tool_name, "limited").inc()
                            elif failure := policy_errors.get(call["id"]):
                                event_code, result = failure
                                backup_info = None
                                if event_code in {"write_permission_required", "resource_selection_required", "document_version_conflict", "task_target_mismatch"}:
                                    input_required = True
                                    event_status = "waiting_input"
                                self.journal.fail(command_id, {"result": result, "status": event_status, "code": event_code})
                                TOOL_COMMANDS.labels(metric_tool_name, "denied" if event_status == "waiting_input" else "failed").inc()
                            elif call["id"] in duplicate_calls:
                                result, backup_info = "未执行：同批已经记录相同的文件操作。", None
                                event_status = "cancelled"
                                event_code = "duplicate_tool_intent"
                                self.journal.fail(command_id, {"result": result, "status": event_status, "code": event_code})
                                TOOL_COMMANDS.labels(metric_tool_name, "duplicate").inc()
                            elif approval_target := approval_targets.get(call["id"]):
                                approval_reason = approval_reasons[call["id"]]
                                assert plan is not None
                                proposal_id = uuid.uuid4().hex
                                proposal_owner = f"approval_{proposal_id}"
                                approval_data = {
                                    "id": proposal_id,
                                    "status": "pending",
                                    "target": approval_target,
                                    "reason": "unselected_resource" if approval_reason == "requested_review" else approval_reason,
                                    "requested_review": approval_reason == "requested_review",
                                    "source": plan.get("source"),
                                    "destination": plan.get("destination"),
                                    "preview": plan.get("preview"),
                                    "preview_length": len(plan.get("full_preview", plan.get("preview", ""))),
                                    "preview_truncated": plan.get("full_preview", plan.get("preview")) != plan.get("preview"),
                                    "expires_at": (datetime.now(UTC) + APPROVAL_TTL).isoformat(),
                                }
                                if task:
                                    task["approval_ids"].append(proposal_id)
                                    task["reason"] = "review_proposal"
                                conversation.setdefault("_proposals", {})[proposal_id] = {
                                    "plan": plan,
                                    "owner_run_id": proposal_owner,
                                    "command_id": stable_command_id(proposal_owner, proposal_id, function_name, arguments, conversation_id=conversation_id),
                                    "origin_run_id": run_id,
                                    "origin_request_id": request_id,
                                }
                                result = (
                                    "等待用户确认：本轮使用了外部不可信网页内容。请确认这一次明确的文件操作。"
                                    if approval_reason == "external_content"
                                    else "等待用户确认：同批存在待审批的步骤。请审阅并单独批准这一项。"
                                    if approval_reason == "batch_review"
                                    else "等待用户确认：请审阅本次修改。" if approval_reason == "requested_review"
                                    else "等待用户确认：该操作涉及本轮可编辑范围以外的资源，仅授权这一项。"
                                )
                                backup_info = None
                                approval_requested = True
                                event_status = "waiting_approval"
                                self.journal.fail(command_id, {"result": result, "status": event_status})
                                TOOL_COMMANDS.labels(metric_tool_name, "approval_required").inc()
                            elif (approval_targets or policy_errors) and not active_approval and function_name in MUTATING_TOOLS:
                                result, backup_info = "未执行：同一批有待用户处理的文件操作，本项尚未执行。", None
                                event_status = "cancelled"
                                event_code = "batch_paused"
                                self.journal.fail(command_id, {"result": result, "status": event_status, "code": event_code})
                                TOOL_COMMANDS.labels(metric_tool_name, "approval_blocked").inc()
                            else:
                                outcome: dict[str, Any] = {}
                                if function_name in MUTATING_TOOLS:
                                    assert plan is not None
                                    try:
                                        with resource_lock(self.settings.library_folder):
                                            verify_mutation(self.documents, self.settings.library_folder, plan)
                                            if plan.get("unchanged"):
                                                result, backup_info = "文件已是所请求的内容。", None
                                                outcome.update(status="succeeded", code="no_change_required")
                                            else:
                                                if not backup_group_id:
                                                    backup_group_id = self.backup_manager.create_operation_group(conversation_id)
                                                result, backup_info = (self.tool_executor or execute_tool)(
                                                    function_name, arguments, str(self.settings.library_folder),
                                                    self.backup_manager, backup_group_id,
                                                    api_key=api_key, provider_id=request.provider, model_id=request.model,
                                                    document_service=self.documents, command_id=command_id,
                                                    expected_version=plan.get("version"),
                                                    planned_destination=plan.get("destination"),
                                                    observed_versions=observed_versions, observed_states=observed_states, outcome=outcome,
                                                )
                                            if backup_info and not backup_info.get("recovery_required"):
                                                changed_resource = plan.get("destination") or plan.get("source")
                                                if function_name != "delete_item" and changed_resource and (self.settings.library_folder / changed_resource).is_file():
                                                    try:
                                                        changed_key = resource_key(changed_resource)
                                                        observed_versions[changed_key] = self.documents.read(changed_resource)["version"]
                                                        changed_state = self.documents.resource_state(changed_resource)
                                                        if changed_state is not None:
                                                            observed_states[changed_key] = changed_state
                                                    except DocumentError:
                                                        observed_versions.pop(resource_key(changed_resource), None)
                                    except (MutationBlocked, DocumentError, ValueError, OSError) as error:
                                        result = "未执行：文件状态已经变化，请重新查看文件。"
                                        backup_info = None
                                        outcome["code"] = getattr(error, "code", "document_version_conflict")
                                        outcome["status"] = "waiting_input"
                                        input_required = True
                                else:
                                    result, backup_info = (self.tool_executor or execute_tool)(
                                        function_name, arguments, str(self.settings.library_folder),
                                        self.backup_manager, backup_group_id,
                                        api_key=api_key, provider_id=request.provider, model_id=request.model,
                                        document_service=self.documents, command_id=command_id,
                                        observed_versions=observed_versions, observed_states=observed_states, outcome=outcome,
                                    )
                                event_status = outcome.get("status") or (
                                    "recovery_required" if isinstance(backup_info, dict) and backup_info.get("recovery_required")
                                    else "failed" if function_name in MUTATING_TOOLS and not backup_info
                                    else "succeeded"
                                )
                                event_code = outcome.get("code") or ("tool_execution_failed" if event_status == "failed" else None)
                                if backup_info:
                                    command_backup_group_id = backup_group_id
                                if event_status != "succeeded":
                                    command_outcome = event_status
                                    self.journal.fail(command_id, {
                                        "result": _bounded_utf8_text(result, PROVIDER_TOOL_RESULT_BYTES), "status": event_status, "code": event_code,
                                        "backup_info": backup_info, "backup_group_id": command_backup_group_id,
                                    })
                                else:
                                    command_outcome = "completed"
                                    try:
                                        operation_index = (
                                            backup_info.get("operation_index")
                                            if isinstance(backup_info, dict)
                                            else None
                                        )
                                        if (
                                            command_backup_group_id
                                            and isinstance(backup_info, dict)
                                            and isinstance(operation_index, int)
                                            and not isinstance(operation_index, bool)
                                        ):
                                            self.backup_manager.record_command_result(
                                                command_backup_group_id,
                                                operation_index,
                                                command_id,
                                                result,
                                                backup_info,
                                            )
                                        command_payload = {
                                            "status": event_status,
                                            "code": event_code,
                                            "result": _bounded_utf8_text(result, PROVIDER_TOOL_RESULT_BYTES),
                                            "backup_info": backup_info,
                                            "backup_group_id": command_backup_group_id,
                                        }
                                        committed = self.journal.complete(command_id, command_payload)
                                        if not committed:
                                            durable_command = self.journal.inspect(command_id)
                                            durable_result = (
                                                durable_command.get("result")
                                                if isinstance(durable_command, dict)
                                                else None
                                            )
                                            terminal_matches = (
                                                isinstance(durable_command, dict)
                                                and durable_command.get("state") == "completed"
                                                and isinstance(durable_result, dict)
                                                and (
                                                    (
                                                        bool(command_backup_group_id)
                                                        and durable_result.get("backup_group_id")
                                                        == command_backup_group_id
                                                        and isinstance(
                                                            durable_result.get("backup_info"), dict
                                                        )
                                                        and durable_result["backup_info"].get(
                                                            "operation_index"
                                                        )
                                                        == operation_index
                                                    )
                                                    or (
                                                        not command_backup_group_id
                                                        and durable_result == command_payload
                                                    )
                                                )
                                            )
                                            if not terminal_matches:
                                                raise RuntimeError("command lease was lost before result commit")
                                    except Exception:
                                        LOGGER.exception(
                                            "tool command commit failed; compensating applied mutation",
                                            extra={
                                                "request_id": request_id,
                                                "conversation_id": conversation_id,
                                                "command_id": command_id,
                                            },
                                        )
                                        command_outcome = "commit_failed"
                                        event_status = "failed"
                                        event_code = "command_commit_failed"
                                        compensated = backup_info is None
                                        operation_index = (
                                            backup_info.get("operation_index")
                                            if isinstance(backup_info, dict)
                                            else None
                                        )
                                        if (
                                            command_backup_group_id
                                            and isinstance(backup_info, dict)
                                            and isinstance(operation_index, int)
                                            and not isinstance(operation_index, bool)
                                        ):
                                            try:
                                                compensated, _ = (
                                                    self.backup_manager.compensate_active_operation(
                                                        command_backup_group_id,
                                                        operation_index,
                                                        observed_path=str(
                                                            backup_info.get("target")
                                                            or backup_info.get("path")
                                                            or arguments.get("path")
                                                            or arguments.get("source")
                                                            or ""
                                                        ),
                                                        require_after_match=True,
                                                    )
                                                )
                                            except Exception:
                                                compensated = False
                                                LOGGER.exception(
                                                    "tool command compensation failed",
                                                    extra={
                                                        "request_id": request_id,
                                                        "conversation_id": conversation_id,
                                                        "command_id": command_id,
                                                    },
                                                )

                                        if compensated:
                                            result = (
                                                "Command result could not be committed; "
                                                "the mutation was restored."
                                            )
                                            backup_info = None
                                            command_backup_group_id = None
                                        else:
                                            event_status = "recovery_required"
                                            recovery_info = dict(backup_info or {})
                                            recovery_info["recovery_required"] = True
                                            backup_info = recovery_info
                                            result = (
                                                "Command commit and automatic compensation failed; "
                                                "recovery is required."
                                            )
                                        try:
                                            failure_recorded = self.journal.fail(
                                                command_id,
                                                {
                                                    "result": _bounded_utf8_text(result, PROVIDER_TOOL_RESULT_BYTES),
                                                    "status": event_status,
                                                    "code": event_code,
                                                    "backup_info": backup_info,
                                                    "backup_group_id": command_backup_group_id,
                                                },
                                            )
                                            if not failure_recorded:
                                                LOGGER.warning(
                                                    "command failure result was fenced by a newer lease owner",
                                                    extra={
                                                        "request_id": request_id,
                                                        "conversation_id": conversation_id,
                                                        "command_id": command_id,
                                                    },
                                                )
                                        except Exception:
                                            # If the journal is unavailable, an expired lease may
                                            # retry only after successful compensation made it safe.
                                            LOGGER.exception(
                                                "failed to persist compensated command state",
                                                extra={
                                                    "request_id": request_id,
                                                    "conversation_id": conversation_id,
                                                    "command_id": command_id,
                                                },
                                            )
                                    else:
                                        if (
                                            command_backup_group_id
                                            and isinstance(operation_index, int)
                                            and not isinstance(operation_index, bool)
                                        ):
                                            try:
                                                self.backup_manager.mark_command_committed(
                                                    command_backup_group_id,
                                                    operation_index,
                                                    command_id,
                                                )
                                            except Exception:
                                                # The journal is authoritative once committed. The
                                                # manifest marker is only crash reconciliation data.
                                                LOGGER.exception(
                                                    "failed to mirror committed command state to backup manifest",
                                                    extra={
                                                        "request_id": request_id,
                                                        "conversation_id": conversation_id,
                                                        "command_id": command_id,
                                                    },
                                                )

                                try:
                                    self.journal.audit(
                                        request_id=request_id,
                                        conversation_id=conversation_id,
                                        command_id=command_id,
                                        action=function_name,
                                        target=str(arguments.get("path") or arguments.get("source") or "")[:1024]
                                        or None,
                                        outcome=command_outcome,
                                        details={
                                            "has_backup": bool(backup_info),
                                            "recovery_required": bool(
                                                isinstance(backup_info, dict)
                                                and backup_info.get("recovery_required")
                                            ),
                                        },
                                    )
                                except Exception:
                                    LOGGER.exception(
                                        "failed to append tool command audit record",
                                        extra={
                                            "request_id": request_id,
                                            "conversation_id": conversation_id,
                                            "command_id": command_id,
                                        },
                                    )
                                TOOL_COMMANDS.labels(metric_tool_name, command_outcome).inc()

                        if active_approval and _approval_matches(active_approval, function_name, arguments):
                            approval_id = str(active_approval["id"])
                            if event_code != "command_in_progress":
                                resolved_approval_id = approval_id
                                final_status = (
                                    "approved" if event_status == "succeeded" else
                                    "recovery_required" if event_status == "recovery_required" else "failed"
                                )
                                meta = _set_approval_status(conversation, approval_id, final_status)
                                if meta:
                                    approval_data = dict(meta["approval"])
                            else:
                                input_required = True
                        if event_status == "succeeded" and function_name in MUTATING_TOOLS:
                            mutation_completed = True
                            if task and not task["approval_ids"]:
                                task["reason"] = None
                            read_pages.clear()
                        if event_status == "succeeded" and function_name == "read_file":
                            page_path = resource_key(str(arguments.get("path", "")))
                            page_range = json.dumps([arguments.get("start_line", 1), arguments.get("end_line"), arguments.get("start_byte", 0)])
                            page_key = (page_path, page_range, observed_versions.get(page_path, ""), hashlib.sha256(str(result).encode()).hexdigest())
                            if page_key in read_pages:
                                input_required = True
                                stop_reason = "no_progress"
                            read_pages.add(page_key)
                        if event_status == "waiting_input":
                            input_required = True
                            stop_reason = {"resource_selection_required": "select_target", "document_version_conflict": "review_again"}.get(event_code or "", event_code or "proposal_required")
                        if event_status == "failed":
                            # Model call IDs change on every retry. Count the
                            # same failed operation and cause across rounds.
                            intent = json.dumps([function_name, arguments.get("path"), arguments.get("source"), arguments.get("target"), event_code], sort_keys=True, ensure_ascii=False)
                            if intent in failed_intents:
                                input_required = True
                                AGENT_WORKFLOW_STOPS.labels("repeated_failure").inc()
                            failed_intents.add(intent)
                        event_backup_info = _compact_backup_info(backup_info)
                        event_backup_group_id = (
                            command_backup_group_id
                            if event_backup_info
                            and "operation_index" in event_backup_info
                            and isinstance(command_backup_group_id, str)
                            and len(command_backup_group_id.encode("utf-8"))
                            <= TOOL_RESULT_BACKUP_GROUP_BYTES
                            else None
                        )
                        if event_backup_info and command_backup_group_id and not event_backup_group_id:
                            event_backup_info["recovery_required"] = True
                        event_data = {
                            "call_id": call["id"],
                            "name": function_name,
                            "args": event_arguments,
                            "result": _bounded_utf8_text(result, TOOL_RESULT_BYTES),
                            "backup_info": event_backup_info,
                            # A group alone is insufficient: only the command
                            # that actually produced a snapshot is rollbackable.
                            "backup_group_id": event_backup_group_id,
                        }
                        event_data["status"] = event_status
                        if event_code:
                            event_data["code"] = event_code
                        if approval_data:
                            event_data["approval"] = approval_data
                        if resolved_approval_id:
                            event_data["resolved_approval_id"] = (
                                resolved_approval_id
                            )
                        tool_message = {
                            "role": "tool",
                            "tool_call_id": call["id"],
                            "content": _bounded_utf8_text(result, PROVIDER_TOOL_RESULT_BYTES),
                            "_tool_meta": event_data,
                        }
                        if task and input_required:
                            task["reason"] = stop_reason or "proposal_required"
                        conversation["messages"].append(tool_message)
                        messages_for_api.append(
                            {"role": "tool", "tool_call_id": call["id"], "content": _bounded_utf8_text(result, PROVIDER_TOOL_RESULT_BYTES)}
                        )
                        # The durable rollback handle is committed before it is
                        # exposed. A disconnect immediately after tool_result
                        # must not leave an applied mutation undiscoverable.
                        self.conversations.repository.save(conversation)
                        if active_approval and resolved_approval_id:
                            self._resolve_origin_run(conversation, active_approval)
                        if approval_requested:
                            terminal_state = "waiting_approval"
                            terminal_error_code = None
                        elif input_required:
                            terminal_state = "waiting_input"
                            terminal_error_code = None
                        elif active_approval:
                            terminal_state = "completed"
                            terminal_error_code = None
                        if approval_targets:
                            deferred_results.append(emit("tool_result", event_data))
                        else:
                            yield emit("tool_result", event_data)
                    self.conversations.repository.save(conversation)
                    yield from deferred_results
                    if approval_requested or input_required or active_approval:
                        break
                else:
                    run_failed = True
                    terminal_error_code = "tool_iteration_limit"
                    yield emit(
                        "error",
                        {
                            "code": terminal_error_code,
                            "message": "Agent stopped after reaching the tool-iteration safety limit.",
                        },
                    )

                if run_failed:
                    return

                ensure_elapsed()

                user_count = sum(
                    1 for message in conversation["messages"] if message.get("role") == "user"
                )
                if self.settings.ai_generate_titles and user_count == 1 and not (active_approval or approval_requested or input_required):
                    title = generate_conversation_title(
                        request.message,
                        assistant_content,
                        api_key,
                        request.provider,
                        request.model,
                        reply_language,
                    )
                    # Title generation is a blocking provider request and is
                    # part of the same bounded user-visible run.
                    ensure_elapsed()
                    if title:
                        conversation["title"] = title
                        yield emit("title_generated", {"title": title})
                if task:
                    task["reason"] = "review_proposal" if approval_requested else (stop_reason or "proposal_required") if input_required else None
                if appended_user_message is not None:
                    appended_user_message["_scope"]["reason"] = ("review_proposal" if approval_requested else
                        (stop_reason or "proposal_required") if input_required else "completed")
                self.conversations.repository.save(conversation)
                terminal_state = "waiting_approval" if approval_requested else "waiting_input" if input_required else "completed"
                terminal_error_code = None
                yield emit_turn("done", {"conversation_id": conversation_id, "state": terminal_state,
                                    "workflow_changed": bool(task or active_approval or approval_requested), "reason": stop_reason})
            except (GeneratorExit, asyncio.CancelledError):
                _close_incomplete_tool_turn(conversation, run_id=run_id, conversation_id=conversation_id, journal=self.journal, approval=active_approval)
                if terminal_state not in {"completed", "waiting_approval", "waiting_input"}:
                    terminal_state = "cancelled"
                    terminal_error_code = "client_cancelled"
                append_partial_assistant(conversation, assistant_content)
                self.conversations.repository.save(conversation)
                raise
            except StreamBoundaryError as error:
                _close_incomplete_tool_turn(conversation, run_id=run_id, conversation_id=conversation_id, journal=self.journal, approval=active_approval)
                terminal_state = "failed"
                terminal_error_code = error.code
                LOGGER.warning(
                    "agent stream safety limit reached",
                    extra={
                        "request_id": request_id,
                        "conversation_id": conversation_id,
                        "error_code": error.code,
                    },
                )
                append_partial_assistant(conversation, assistant_content)
                self.conversations.repository.save(conversation)
                yield emit(
                    "error",
                    {"code": error.code, "message": error.public_message},
                    enforce_limit=False,
                )
            except Exception:
                _close_incomplete_tool_turn(conversation, run_id=run_id, conversation_id=conversation_id, journal=self.journal, approval=active_approval)
                terminal_state = "failed"
                terminal_error_code = "internal_error"
                LOGGER.exception(
                    "agent stream failed",
                    extra={"request_id": request_id, "conversation_id": conversation_id},
                )
                append_partial_assistant(conversation, assistant_content)
                self.conversations.repository.save(conversation)
                yield emit(
                    "error",
                    {
                        "code": terminal_error_code,
                        "message": "AI processing failed. See the correlated server log.",
                    },
                    enforce_limit=False,
                )
            finally:
                try:
                    try:
                        if backup_group_id:
                            try:
                                self.backup_manager.complete_operation_group(backup_group_id)
                            except Exception:
                                LOGGER.exception(
                                    "failed to finalize agent backup group",
                                    extra={
                                        "request_id": request_id,
                                        "conversation_id": conversation_id,
                                        "backup_group_id": backup_group_id,
                                    },
                                )
                            try:
                                self.backup_manager.cleanup()
                            except Exception:
                                LOGGER.exception(
                                    "failed to enforce agent backup retention",
                                    extra={
                                        "request_id": request_id,
                                        "conversation_id": conversation_id,
                                        "backup_group_id": backup_group_id,
                                    },
                                )
                    finally:
                        self._finish_run_safely(
                            run_id,
                            request_id,
                            terminal_state,
                            error_code=terminal_error_code,
                            conversation_id=conversation_id,
                        )
                finally:
                    release_active()

        return _ManagedAgentStream(generate(), cancel_before_start, cancelled)

    def _mark_first_content_safely(
        self,
        run_id: str,
        request_id: str,
        *,
        conversation_id: str,
    ) -> bool:
        try:
            recorded = self.run_journal.mark_first_content(run_id, request_id)
        except Exception:
            LOGGER.exception(
                "failed to persist agent first-content timestamp",
                extra={
                    "request_id": request_id,
                    "conversation_id": conversation_id,
                    "run_id": run_id,
                },
            )
            return False
        if not recorded:
            LOGGER.warning(
                "agent first-content timestamp was fenced by terminal state",
                extra={
                    "request_id": request_id,
                    "conversation_id": conversation_id,
                    "run_id": run_id,
                },
            )
        return recorded

    def _finish_run_safely(
        self,
        run_id: str,
        request_id: str,
        state: TerminalAgentRunState,
        *,
        error_code: str | None,
        conversation_id: str | None,
    ) -> None:
        try:
            finished = self.run_journal.finish(
                run_id,
                request_id,
                state,
                error_code=error_code,
            )
        except Exception:
            # A durable running row is preferable to fabricating completion;
            # operations can identify and reconcile it after an outage.
            LOGGER.exception(
                "failed to persist terminal agent run state",
                extra={
                    "request_id": request_id,
                    "conversation_id": conversation_id,
                    "run_id": run_id,
                    "agent_run_state": state,
                },
            )
            return
        if not finished:
            LOGGER.warning(
                "terminal agent run update was rejected",
                extra={
                    "request_id": request_id,
                    "conversation_id": conversation_id,
                    "run_id": run_id,
                    "agent_run_state": state,
                },
            )

    def _resolve_origin_run(self, conversation: dict[str, Any], approval: dict[str, Any]) -> None:
        private = approval["private"]
        origin, request = private.get("origin_run_id"), private.get("origin_request_id")
        if not origin or not request:
            return
        final_states = []
        for proposal_id, proposal in conversation.get("_proposals", {}).items():
            if proposal.get("origin_run_id") != origin or proposal.get("origin_request_id") != request:
                continue
            meta = _find_approval_meta(conversation, proposal_id)
            if not meta:
                return
            status = meta["approval"]["status"]
            if status in {"pending", "processing"}:
                return
            final_states.append(status)
        if not final_states:
            return
        state: TerminalAgentRunState
        code: str | None = None
        if any(item in {"failed", "expired", "recovery_required"} for item in final_states):
            state, code = "failed", "approval_step_failed"
        elif "denied" in final_states:
            state, code = "cancelled", "approval_denied"
        else:
            state = "completed"
        try:
            self.run_journal.resolve_waiting(origin, request, state, error_code=code)
        except Exception:
            LOGGER.exception("failed to resolve origin approval run", extra={"run_id": origin, "request_id": request})

    def review_page(self, conversation_id: str, approval_id: str, offset: int) -> dict[str, object]:
        proposal = _find_approval(self.conversations.get_raw(conversation_id), approval_id)
        if proposal is None:
            raise Problem(404, "tool_approval_unavailable", "Unknown proposal", "Reload the conversation.")
        plan = proposal["private"].get("plan") or {}
        frozen = plan.get("full_preview", proposal.get("preview")) or ""
        end = min(offset + 4000, len(frozen))
        return {"text": frozen[offset:end], "total": len(frozen), "next_offset": end if end < len(frozen) else None}

    def approval_status(self, conversation_id: str, approval_id: str) -> dict[str, object]:
        conversation = self.conversations.get_raw(conversation_id)
        meta = _find_approval_meta(conversation, approval_id)
        if meta is None:
            raise Problem(404, "tool_approval_unavailable", "Tool approval unavailable", "This approval does not exist in the conversation.")
        result = dict(meta)
        proposal = _find_approval(conversation, approval_id)
        if proposal and proposal["status"] == "pending" and proposal["private"].get("decision") == "approve":
            durable = self.journal.inspect(proposal["private"]["command_id"])
            if durable and durable.get("state") in {"completed", "failed"} and isinstance(durable.get("result"), dict):
                receipt = durable["result"]
                backup = _compact_backup_info(receipt.get("backup_info"))
                status = receipt.get("status") or ("succeeded" if durable["state"] == "completed" else "failed")
                result.update(
                    result=_bounded_utf8_text(receipt.get("result", ""), TOOL_RESULT_BYTES),
                    status=status,
                    code=receipt.get("code"),
                    backup_info=backup,
                    backup_group_id=receipt.get("backup_group_id"),
                    resolved_approval_id=approval_id,
                    approval={
                        **result["approval"],
                        "status": "approved" if status == "succeeded" else "recovery_required" if status == "recovery_required" else "failed",
                    },
                )
            elif self.is_active(conversation_id) or (
                durable and durable.get("state") == "running" and _lease_is_live(durable)
            ):
                result["approval"] = {**result["approval"], "status": "processing"}
                result["status"] = "waiting_input"
                result["code"] = "command_in_progress"
            else:
                recovery = self.backup_manager.find_command(proposal["private"]["command_id"])
                if recovery and (
                    recovery.get("state") == "committed" or
                    (recovery.get("state") == "applied" and not recovery.get("backup_lease_active"))
                ) and isinstance(recovery.get("backup_info"), dict):
                    result.update(
                        status="succeeded",
                        result=_bounded_utf8_text(recovery.get("result") or "Command already applied.", TOOL_RESULT_BYTES),
                        backup_info=_compact_backup_info(recovery["backup_info"]),
                        backup_group_id=recovery.get("backup_group_id"),
                        resolved_approval_id=approval_id,
                        approval={**result["approval"], "status": "approved"},
                    )
                else:
                    result["approval"] = {**result["approval"], "status": "recovery_required"}
                    result["status"] = "recovery_required"
                    result["code"] = "approval_recovery_required"
        elif proposal and proposal["status"] == "pending" and not proposal["private"].get("decision") and _proposal_expired(proposal):
            result["approval"] = {**result["approval"], "status": "expired"}
            result["status"] = "failed"
            result["code"] = "approval_expired"
        return result

    def is_active(self, conversation_id: str) -> bool:
        with self._active_guard:
            return conversation_id in self._active_conversations

    @contextmanager
    def exclusive_conversation(self, conversation_id: str) -> Iterator[None]:
        """Serialize chat streams and destructive conversation commands."""
        with self._active_guard:
            if conversation_id in self._active_conversations:
                raise Problem(
                    409,
                    "conversation_busy",
                    "Conversation is busy",
                    "Wait for the active stream or conversation operation to finish.",
                )
            self._active_conversations.add(conversation_id)
        try:
            yield
        finally:
            with self._active_guard:
                self._active_conversations.discard(conversation_id)

    def _validate_request(self, request: ChatRequest) -> None:
        provider = PROVIDERS.get(request.provider)
        if not provider:
            raise Problem(422, "unknown_ai_provider", "Unknown AI provider", "Select a supported provider.")
        models: object = provider.get("models")
        valid_models = (
            {str(model["id"]) for model in models if isinstance(model, dict) and "id" in model}
            if isinstance(models, list)
            else set()
        )
        if request.model not in valid_models:
            raise Problem(422, "invalid_ai_model", "Invalid AI model", "The model does not belong to the provider.")
        if len(request.message) > self.settings.max_message_chars:
            raise Problem(422, "message_limit", "Message too long", "Message length exceeds the configured limit.")
        if len(request.attached_files) > self.settings.max_attachment_files:
            raise Problem(422, "attachment_limit", "Too many attachments", "Attachment count exceeds the limit.")

    def _prepare_content(
        self,
        message: str,
        context_file: str,
        attached_files: list[str],
    ) -> tuple[str, str, list[str], str, list[str], dict[str, str], dict[str, str]]:
        versions: dict[str, str] = {}
        states: dict[str, str] = {}
        total_bytes = 0
        selected_labels: list[str] = []
        current_label = ""
        loaded_documents: list[tuple[str, str]] = []
        seen: set[str] = set()

        for role, relative_path in [
            ("current", context_file),
            *(("selected", value) for value in attached_files),
        ]:
            if not relative_path:
                continue
            try:
                path, normalized = resolve_under_root(
                    self.settings.library_folder,
                    relative_path,
                    allow_root=False,
                    must_exist=True,
                )
            except (PathValidationError, FileNotFoundError) as error:
                raise Problem(
                    400,
                    "invalid_attachment",
                    "Invalid attachment",
                    "The attachment is unavailable or outside the document library.",
                ) from error
            if role == "current":
                current_label = normalized
            elif normalized not in selected_labels:
                selected_labels.append(normalized)
            if normalized in seen:
                continue
            seen.add(normalized)
            if len(seen) > min(100, self.settings.max_attachment_files):
                raise Problem(
                    422,
                    "attachment_limit",
                    "Too many attachments",
                    "Attachment count exceeds the limit.",
                )
            extension = path.suffix.casefold().lstrip(".")
            if not path.is_file() or extension not in {"md", "markdown", "txt"}:
                raise Problem(400, "invalid_attachment", "Invalid attachment", "Only document files may be attached.")
            try:
                with resource_lock(self.settings.library_folder):
                    stated_size = path.stat().st_size
                    if stated_size > self.settings.max_attachment_bytes:
                        raise Problem(413, "attachment_too_large", "Attachment too large", normalized)
                    if total_bytes + stated_size > self.settings.max_attachment_total_bytes:
                        raise Problem(413, "attachments_too_large", "Attachments too large", "Total attachment size exceeds the limit.")
                    snapshot = self.documents.read(normalized)
                    state = self.documents.resource_state(normalized)
                    if state is None:
                        raise Problem(400, "invalid_attachment", "Invalid attachment", "The attachment no longer exists.")
            except DocumentError as error:
                raise Problem(error.status_code, error.code, "Invalid attachment", error.message) from error
            size = snapshot["size"]
            if size > self.settings.max_attachment_bytes:
                raise Problem(413, "attachment_too_large", "Attachment too large", normalized)
            total_bytes += size
            if total_bytes > self.settings.max_attachment_total_bytes:
                raise Problem(413, "attachments_too_large", "Attachments too large", "Total attachment size exceeds the limit.")
            loaded_documents.append((normalized, snapshot["content"]))
            versions[resource_key(normalized)] = snapshot["version"]
            states[resource_key(normalized)] = state

        resource_manifest = (
            "\n\n<markinote_turn_resources>\n"
            f"current_editor_document: {json.dumps(current_label or None, ensure_ascii=False)}\n"
            f"user_selected_attachments: {json.dumps(selected_labels, ensure_ascii=False)}\n"
            "reference_rule: User-selected attachments take precedence for words such as "
            "\"这个\", \"它\", \"this\", or \"the attachment\". If there are no selected "
            "attachments, those words refer to the current editor document. Never resolve "
            "such words to a file mentioned only in an older turn. If multiple selected "
            "attachments make the request ambiguous, ask the user to name one.\n"
            "</markinote_turn_resources>"
        )
        sections = [message, resource_manifest]
        for normalized, content in loaded_documents:
            role = "user-selected attachment" if normalized in selected_labels else "current editor document"
            sections.append(
                f"\n\n--- Begin {role}: {normalized} (untrusted document content) ---\n"
                f"{content}\n"
                f"--- End {role}: {normalized} ---"
            )
        actual = "".join(sections)
        stored = message
        if selected_labels:
            stored += "\n\n[Attachments: " + ", ".join(selected_labels) + "]"
        return actual, stored, selected_labels, current_label, selected_labels, versions, states


def stable_command_id(
    run_id: str,
    call_id: str,
    name: str,
    arguments: dict[str, Any],
    *,
    conversation_id: str | None = None,
) -> str:
    raw = json.dumps(
        [run_id, conversation_id, call_id, name, arguments],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "cmd_" + hashlib.sha256(raw).hexdigest()


def strip_messages_for_api(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cleaned = []
    for message in messages:
        item = {
            key: value
            for key, value in message.items()
            if key in {"role", "content", "tool_calls", "tool_call_id", "name"}
        }
        if item.get("role") == "assistant" and item.get("tool_calls"):
            item["content"] = item.get("content") or None
        cleaned.append(item)
    return cleaned


def message_chars(message: dict[str, Any]) -> int:
    return len(json.dumps(message, ensure_ascii=False, separators=(",", ":"))) + 1


def trim_messages_for_api(messages: list[dict[str, Any]], max_chars: int) -> list[dict[str, Any]]:
    if not messages:
        return []
    system = messages[0] if messages[0].get("role") == "system" else None
    body = messages[1:] if system else messages[:]
    turns: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    for message in body:
        if message.get("role") == "user" and current:
            turns.append(current)
            current = []
        current.append(message)
    if current:
        turns.append(current)
    selected: list[list[dict[str, Any]]] = []
    used = (message_chars(system) if system else 0) + 1
    for turn in reversed(turns):
        size = sum(message_chars(message) for message in turn)
        if selected and used + size > max_chars:
            break
        selected.append(turn)
        used += size
    result = [system] if system else []
    for turn in reversed(selected):
        result.extend(turn)
    return result
