"""Project actionable work from durable conversation turns and proposal receipts."""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any


def task_records(conversation: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        task["id"]: task
        for message in conversation.get("messages", [])
        if isinstance(task := message.get("_edit_task"), dict)
    }


def pending_tasks(conversation: dict[str, Any]) -> list[dict[str, Any]]:
    records = task_records(conversation)
    receipts = {
        approval["id"]: meta
        for message in conversation.get("messages", [])
        if isinstance(meta := message.get("_tool_meta"), dict)
        and isinstance(approval := meta.get("approval"), dict)
    }
    tasks = []
    assigned = set()
    now = datetime.now(UTC)
    for task_id, record in records.items():
        ids = record.get("approval_ids", [])
        assigned.update(ids)
        reason = record.get("reason")
        active_ids = []
        for aid in ids:
            meta = receipts.get(aid, {})
            approval = meta.get("approval", {})
            status = approval.get("status")
            if status == "pending":
                try:
                    expired = datetime.fromisoformat(approval["expires_at"]) <= now
                except (KeyError, ValueError, TypeError):
                    expired = True
                if expired and not conversation.get("_proposals", {}).get(aid, {}).get("decision"):
                    reason = "review_again"
                else:
                    active_ids.append(aid)
            elif status == "expired" or meta.get("code") == "document_version_conflict":
                reason = "review_again"
        if active_ids:
            reason = "review_proposal"
        elif reason == "review_proposal":
            reason = None
        if reason:
            task = {"id": task_id, "revision": record["revision"], "reason": reason,
                    "targets": record["targets"], "title": record["title"], "approval_ids": active_ids}
            if record.get("mode") in {"edit", "review"}:
                task["mode"] = record["mode"]
            tasks.append(task)
    # Proposals saved by older clients are still accessible without guessing a task target.
    for aid, meta in receipts.items():
        approval = meta["approval"]
        if aid not in assigned and approval.get("status") == "pending":
            try:
                if datetime.fromisoformat(approval["expires_at"]) <= now:
                    continue
            except (KeyError, TypeError, ValueError):
                continue
            tasks.append({"id": aid, "revision": 0, "reason": "review_proposal", "targets": [approval["target"]],
                          "title": approval["target"], "approval_ids": [aid]})
    return tasks
