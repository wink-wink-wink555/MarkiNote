"""Conversation application use cases."""
from __future__ import annotations

import copy
import uuid
from datetime import UTC, datetime
from typing import Any

from markinote_api.modules.conversations.message_identity import user_message_id, user_message_kind
from markinote_api.modules.conversations.repository import (
    ConversationData,
    ConversationRepository,
    JsonConversationRepository,
)
from markinote_api.modules.conversations.saga import ConversationRollbackSaga, prune_removed_proposals
from markinote_api.modules.conversations.tasks import pending_tasks
from markinote_api.modules.operations.backup import BackupManager
from markinote_api.platform.errors import Problem
from markinote_api.platform.paths import PathValidationError, validate_storage_id


class ConversationService:
    def __init__(self, repository: ConversationRepository, backup_manager: BackupManager):
        self.repository = repository
        self.backup_manager = backup_manager
        self.rollback_sagas = ConversationRollbackSaga(backup_manager)

    def list(self) -> list[dict[str, Any]]:
        values = self.repository.list()
        values.sort(key=lambda value: str(value.get("updated_at", "")), reverse=True)
        return [
            {
                "id": value.get("id"),
                "title": value.get("title", "New conversation"),
                "pending_count": len(pending_tasks(value)) if "messages" in value else value.get("_pending_count", 0),
                "created_at": value.get("created_at"),
                "updated_at": value.get("updated_at"),
                "message_count": int(
                    value.get(
                        "message_count",
                        sum(
                            1
                            for item in value.get("messages", [])
                            if isinstance(item, dict) and item.get("role") != "system"
                        ),
                    )
                ),
            }
            for value in values
        ]

    def get_raw(self, conversation_id: str) -> ConversationData:
        self._validate_id(conversation_id)
        conversation = self.repository.get(conversation_id)
        if not conversation:
            raise Problem(404, "conversation_not_found", "Conversation not found", "The conversation does not exist.")
        return conversation

    def get_display(self, conversation_id: str) -> dict[str, Any]:
        conversation = self.get_raw(conversation_id)
        messages = []
        manifest_cache: dict[str, Any] = {}
        for message_index, message in enumerate(conversation.get("messages", [])):
            if not isinstance(message, dict) or message.get("role") == "system":
                continue
            item = {
                "role": message.get("role"),
                "content": message.get("_display_content", message.get("content", "")),
            }
            if message.get("role") == "user":
                item["message_id"] = user_message_id(conversation_id, message_index, message)
                item["message_kind"] = user_message_kind(message)
            for source, destination in (
                ("tool_calls", "tool_calls"),
                ("tool_call_id", "tool_call_id"),
                ("_tool_meta", "tool_meta"),
                ("_reasoning", "reasoning"),
                ("_attachments", "attachments"),
                ("_context_file", "context_file"),
                ("_scope", "scope"),
            ):
                if message.get(source) is not None:
                    item[destination] = message[source]
            metadata = item.get("tool_meta")
            if isinstance(metadata, dict):
                group = metadata.get("backup_group_id")
                info = metadata.get("backup_info")
                index = info.get("operation_index") if isinstance(info, dict) else None
                if isinstance(group, str) and isinstance(index, int) and not isinstance(index, bool):
                    if group not in manifest_cache:
                        try:
                            manifest_cache[group] = self.backup_manager.get_group_manifest(group)
                        except (OSError, ValueError):
                            manifest_cache[group] = None
                    manifest = manifest_cache[group]
                    if isinstance(manifest, dict):
                        operation = next(
                            (op for op in manifest.get("operations", [])
                             if isinstance(op, dict) and op.get("index") == index), None,
                        )
                        if operation and operation.get("rolled_back_at"):
                            item["tool_meta"] = {
                                **metadata, "status": "rolled_back",
                            }
                        elif operation and (
                            operation.get("rollback_in_flight") or operation.get("rollback_error")
                        ):
                            item["tool_meta"] = {**metadata, "status": "recovery_required"}
            messages.append(item)
        return {
            "id": conversation["id"],
            "title": conversation.get("title", "New conversation"),
            "revision": conversation.get("_revision", 0),
            "messages": messages,
            "tasks": pending_tasks(conversation),
        }

    def diagnostics(self) -> dict[str, Any]:
        if isinstance(self.repository, JsonConversationRepository):
            _, errors = self.repository.scan()
            return {
                "backend": "json",
                "storage_ready": not errors,
                "invalid_count": len(errors),
                "issues": [
                    {"record": error["file"], "code": error["code"]}
                    for error in errors[:200]
                ],
            }
        return {
            "backend": "database",
            "storage_ready": self.repository.ready(),
            "invalid_count": 0,
            "issues": [],
        }

    def create(self, user_message: str, system_prompt: str) -> ConversationData:
        now = datetime.now(UTC).isoformat()
        value: ConversationData = {
            "id": uuid.uuid4().hex[:12],
            "title": user_message[:30] or "New conversation",
            "created_at": now,
            "updated_at": now,
            "messages": [{"role": "system", "content": system_prompt}],
        }
        self.repository.save(value)
        return value

    def rename(self, conversation_id: str, title: str) -> str:
        value = self.get_raw(conversation_id)
        cleaned = title.strip()
        if not cleaned:
            raise Problem(422, "invalid_title", "Invalid title", "The title cannot be empty.")
        value["title"] = cleaned[:100]
        self.repository.save(value)
        return value["title"]

    def delete(self, conversation_id: str) -> int:
        self._validate_id(conversation_id)
        self.get_raw(conversation_id)
        # Resolve interrupted work first. A Saga that still cannot be
        # compensated blocks deletion and retains every recovery payload; a
        # successfully resolved record becomes terminal and can be removed.
        self.rollback_sagas.recover(self.repository, conversation_id)
        # Terminal Saga history is no longer needed for recovery and may refer
        # to conversation content. Remove it before deleting the authoritative
        # conversation so an I/O failure can fail closed.
        self.rollback_sagas.delete_terminal_records(conversation_id)
        if not self.repository.delete(conversation_id):
            raise Problem(
                404,
                "conversation_not_found",
                "Conversation not found",
                "The conversation does not exist.",
            )
        return self.backup_manager.delete_conversation_backups(conversation_id)

    def save_partial(
        self, conversation_id: str, content: str, reasoning: str = "", *, expected_revision: int | None = None
    ) -> bool:
        value = self.get_raw(conversation_id)
        if expected_revision is None:
            raise Problem(
                428, "conversation_revision_required", "Conversation revision required",
                "Load the current conversation revision before saving a partial response.",
            )
        if expected_revision != value.get("_revision"):
            raise Problem(
                409, "conversation_revision_conflict", "Conversation changed",
                "A stale partial response cannot be added to a newer conversation.",
            )
        changed = append_partial_assistant(value, content, reasoning)
        if changed:
            self.repository.save(value)
        return changed

    def record_rollback(self, conversation_id: str, group_id: str, operation_index: int) -> None:
        self._validate_id(conversation_id)
        value = self.repository.get(conversation_id)
        if value is None:
            return
        changed = False
        for message in value.get("messages", []):
            if not isinstance(message, dict):
                continue
            metadata = message.get("_tool_meta")
            if not isinstance(metadata, dict) or metadata.get("backup_group_id") != group_id:
                continue
            info = metadata.get("backup_info")
            if (
                isinstance(info, dict)
                and info.get("operation_index") == operation_index
                and not isinstance(info.get("operation_index"), bool)
                and metadata.get("status") != "rolled_back"
            ):
                metadata["status"] = "rolled_back"
                changed = True
        if changed:
            self.repository.save(value)

    def truncate(
        self, conversation_id: str, user_message_number: int | None = None,
        include_user_message: bool = True, *, message_id: str | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        if (user_message_number is None) == (message_id is None):
            raise Problem(422, "invalid_message_selector", "Invalid message selector",
                          "Provide either a message identifier or a legacy message number.")
        if message_id is not None and expected_revision is None:
            raise Problem(428, "conversation_revision_required", "Conversation revision required",
                          "Load the conversation revision before selecting a message.")
        value = self.get_raw(conversation_id)
        self._check_truncation_revision(value, expected_revision)
        self.rollback_sagas.recover(self.repository, conversation_id)
        value = self.get_raw(conversation_id)
        self._check_truncation_revision(value, expected_revision)
        messages = value.get("messages", [])
        users = [(index, message) for index, message in enumerate(messages)
                 if isinstance(message, dict) and message.get("role") == "user"]
        if message_id is not None:
            matches = [(index, message) for index, message in users
                       if user_message_id(conversation_id, index, message) == message_id]
        else:
            if expected_revision is None and any(user_message_kind(message) == "approval_decision" for _, message in users):
                raise Problem(428, "conversation_revision_required", "Conversation revision required",
                              "Reload this conversation and select the message by its stable identifier.")
            matches = [entry for number, entry in enumerate(users) if number == user_message_number]
        if message_id is not None and len(matches) != 1:
            raise Problem(409, "conversation_message_changed", "Conversation message changed",
                          "The selected message is unavailable. Reload the conversation.")
        if matches:
            index, message = matches[0]
            if user_message_kind(message) == "approval_decision":
                raise Problem(422, "approval_decision_not_editable", "Approval decision is not a chat message",
                              "Select the ordinary user message or roll back the exact file operation.")
            truncate_at = index if include_user_message else index + 1
        else:
            truncate_at = len(messages)
        if truncate_at == len(messages):
            return {
                "committed": True,
                "message": "Nothing to truncate",
                "rollback_results": [],
                "revision": value["_revision"],
            }

        removed = messages[truncate_at:]
        rollback_steps: list[dict[str, Any]] = []
        seen_steps: set[tuple[str, int | None]] = set()
        for message in removed:
            if not isinstance(message, dict):
                continue
            tool_meta = message.get("_tool_meta") or {}
            if not isinstance(tool_meta, dict):
                continue
            group = tool_meta.get("backup_group_id")
            if not isinstance(group, str):
                continue
            backup_info = tool_meta.get("backup_info") or {}
            operation_index = (
                backup_info.get("operation_index") if isinstance(backup_info, dict) else None
            )
            if isinstance(operation_index, bool) or not isinstance(operation_index, int):
                # Some older messages only retained a backup group ID. Resolve
                # it solely when the manifest has exactly one operation and
                # it belongs to this conversation.
                manifest = self.backup_manager.get_group_manifest(group)
                operations = manifest.get("operations", []) if manifest else []
                if (
                    not manifest
                    or manifest.get("conversation_id") != conversation_id
                    or not isinstance(operations, list)
                    or len(operations) != 1
                    or not isinstance(operations[0], dict)
                    or not isinstance(operations[0].get("index"), int)
                    or isinstance(operations[0].get("index"), bool)
                ):
                    return {
                        "committed": False,
                        "message": "Conversation was not truncated because rollback scope is ambiguous",
                        "rollback_results": [{
                            "group_id": group,
                            "success": False,
                            "message": "An older backup cannot verify the exact operation; manual review required.",
                        }],
                    }
                operation_index = operations[0]["index"]
            key = (group, operation_index)
            for retained in messages[:truncate_at]:
                if not isinstance(retained, dict):
                    continue
                retained_meta = retained.get("_tool_meta") or {}
                if not isinstance(retained_meta, dict) or retained_meta.get("backup_group_id") != group:
                    continue
                retained_info = retained_meta.get("backup_info") or {}
                retained_index = retained_info.get("operation_index") if isinstance(retained_info, dict) else None
                if not isinstance(retained_index, int) or isinstance(retained_index, bool):
                    return {
                        "committed": False,
                        "message": "Conversation was not truncated because rollback scope is ambiguous",
                        "rollback_results": [{
                            "group_id": group, "success": False,
                            "message": "An older backup cannot verify whether the operation belongs to retained history.",
                        }],
                    }
                if retained_index == operation_index:
                    break
            else:
                retained = None
            if retained is not None:
                continue
            if key not in seen_steps:
                seen_steps.add(key)
                rollback_steps.append(
                    {"group_id": group, "operation_index": operation_index}
                )

        target_messages = copy.deepcopy(messages[:truncate_at])
        if not rollback_steps:
            value["messages"] = target_messages
            prune_removed_proposals(value)
            self.repository.save(value)
            return {
                "committed": True,
                "message": "Conversation truncated",
                "rollback_results": [],
                "revision": value["_revision"],
            }

        committed, rollback_results = self.rollback_sagas.execute(
            self.repository,
            value,
            target_messages,
            list(reversed(rollback_steps)),
        )
        if not committed:
            return {
                "committed": False,
                "message": "Conversation was not truncated because file rollback failed",
                "rollback_results": rollback_results,
            }
        return {
            "committed": True,
            "message": "Conversation truncated",
            "rollback_results": rollback_results,
            "revision": self.get_raw(conversation_id)["_revision"],
        }

    @staticmethod
    def _check_truncation_revision(value: ConversationData, expected_revision: int | None) -> None:
        if expected_revision is not None and expected_revision != value.get("_revision"):
            raise Problem(409, "conversation_revision_conflict", "Conversation changed",
                          "A stale message selection cannot truncate a newer conversation.")

    @staticmethod
    def _validate_id(value: str) -> None:
        try:
            validate_storage_id(value, "conversation id")
        except PathValidationError as error:
            raise Problem(
                400,
                "invalid_conversation_id",
                "Invalid conversation id",
                "The conversation identifier does not match the accepted format.",
            ) from error


def append_partial_assistant(conversation: ConversationData, content: str, reasoning: str = "") -> bool:
    if not content and not reasoning:
        return False
    messages = conversation.setdefault("messages", [])
    if messages and messages[-1].get("role") == "assistant":
        existing = messages[-1].get("content", "")
        if existing == content:
            if reasoning and not messages[-1].get("_reasoning"):
                messages[-1]["_reasoning"] = reasoning
                return True
            return False
        if existing and content.startswith(existing) and not messages[-1].get("tool_calls"):
            messages[-1]["content"] = content
            if reasoning:
                messages[-1]["_reasoning"] = reasoning
            return True
    message = {"role": "assistant", "content": content or "(interrupted)"}
    if reasoning:
        message["_reasoning"] = reasoning
    messages.append(message)
    return True
