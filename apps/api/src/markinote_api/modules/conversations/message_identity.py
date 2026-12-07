"""Stable identity for user messages, including historical conversations."""
from __future__ import annotations

import json
import uuid
from typing import Any, Literal

MessageKind = Literal["message", "approval_decision"]


def user_message_kind(message: dict[str, Any]) -> MessageKind:
    scope = message.get("_scope")
    if message.get("_message_kind") == "approval_decision" or (
        isinstance(scope, dict)
        and (scope.get("reason") == "approval_decision" or scope.get("approval_id") is not None)
    ):
        return "approval_decision"
    return "message"


def user_message_id(conversation_id: str, index: int, message: dict[str, Any]) -> str:
    stored = message.get("_message_id")
    if isinstance(stored, str) and stored:
        return stored
    # Prior stores have no explicit IDs. Conversations only append to or
    # truncate the tail of their message sequence, so the original index
    # and immutable user content identify the retained historical prefix.
    # These identifiers are also guarded by the conversation revision.
    key = json.dumps(
        [conversation_id, index, message.get("_display_content", message.get("content", ""))],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return "legacy_" + uuid.uuid5(uuid.NAMESPACE_URL, key).hex
