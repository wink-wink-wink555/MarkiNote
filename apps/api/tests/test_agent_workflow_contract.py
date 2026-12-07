"""Regression coverage for optimistic writes and human-controlled Agent steps."""
from __future__ import annotations

import json
from unittest import mock

import pytest
from prometheus_client import REGISTRY

from markinote_api.modules.agent.mutations import scope_requires_approval
from markinote_api.modules.agent.schemas import ChatRequest

from .test_platform_api import build_client


def _events(response):
    assert response.status_code == 200, response.text
    return [
        json.loads(line.removeprefix("data: "))
        for line in response.text.splitlines()
        if line.startswith("data: ")
    ]


def _tool(name, args, call_id="call", index=0):
    yield {"type": "tool_call_start", "index": index, "id": call_id, "name": name}
    yield {"type": "tool_call_args", "index": index, "arguments": json.dumps(args)}


def _chat(client, **overrides):
    return _events(client.post("/api/v1/agent/chat", json={
        "message": "Update the note.",
        "api_key": "test-only",
        "allow_write_tools": True,
        **overrides,
    }))


def _results(events):
    return [event["data"] for event in events if event["type"] == "tool_result"]


def _conversation(events):
    return next(event["data"]["id"] for event in events if event["type"] == "conversation_id")


def _state(events):
    return next(event["data"]["state"] for event in events if event["type"] == "done")


def test_file_scope_obeys_filesystem_identity(tmp_path):
    original = tmp_path / "Note.md"
    original.write_text("selected reference", encoding="utf-8")
    alternative = tmp_path / "note.md"
    if alternative.exists():
        # Case-insensitive filesystem: the alternate spelling is the same file.
        assert not scope_requires_approval(tmp_path, "write_file", "note.md", None, ["Note.md"], [])
    else:
        alternative.write_text("separate reference", encoding="utf-8")
        assert scope_requires_approval(tmp_path, "write_file", "note.md", None, ["Note.md"], [])
    assert not scope_requires_approval(tmp_path, "write_file", "Note.md", None, ["Note.md"], [])


def test_identical_failed_read_stops_without_consuming_all_rounds():
    client, temp = build_client()
    try:
        calls = 0
        labels = {"reason": "repeated_failure"}
        metric = "markinote_agent_workflow_stops_total"
        before = REGISTRY.get_sample_value(metric, labels) or 0

        def provider(*_args):
            nonlocal calls
            calls += 1
            yield from _tool("read_file", {"path": "missing.md"}, call_id=f"read-{calls}")
            yield {"type": "tool_calls_complete"}

        client.app.state.agent_service.provider_stream = provider
        events = _chat(client, message="Read missing.md", allow_write_tools=False)
        assert calls == 2
        assert _state(events) == "waiting_input"
        assert all(result["status"] == "failed" for result in _results(events))
        assert REGISTRY.get_sample_value(metric, labels) == before + 1
    finally:
        client.close()
        temp.cleanup()


@pytest.mark.parametrize("operation", ["write_file", "edit_file"])
def test_agent_preserves_user_save_during_model_wait(operation):
    client, temp = build_client()
    try:
        service = client.app.state.agent_service
        note = client.app.state.settings.library_folder / "note.md"
        note.write_text("base", encoding="utf-8")
        version = service.documents.read("note.md")["version"]

        def provider(*_args):
            service.documents.save("note.md", "human edit", expected_version=version)
            arguments = (
                {"path": "note.md", "content": "agent edit"}
                if operation == "write_file"
                else {"path": "note.md", "old_text": "base", "new_text": "agent edit"}
            )
            yield from _tool(operation, arguments)
            yield {"type": "tool_calls_complete"}

        service.provider_stream = provider
        events = _chat(client, context_file="note.md", context_version=version)
        result, = _results(events)
        assert result["code"] == "document_version_conflict"
        assert result["status"] == "waiting_input"
        assert result["backup_info"] is None
        assert _state(events) == "waiting_input"
        assert note.read_text(encoding="utf-8") == "human edit"
    finally:
        client.close()
        temp.cleanup()


def test_disabled_write_stops_after_single_provider_round():
    client, temp = build_client()
    try:
        service = client.app.state.agent_service
        note = client.app.state.settings.library_folder / "note.md"
        note.write_text("base", encoding="utf-8")
        calls = 0

        def provider(_messages, tools, *_args):
            nonlocal calls
            calls += 1
            assert "write_file" not in {tool["function"]["name"] for tool in tools}
            yield from _tool("write_file", {"path": "note.md", "content": "agent edit"})
            yield {"type": "tool_calls_complete"}

        service.provider_stream = provider
        with mock.patch("markinote_api.modules.agent.service.execute_tool") as executor:
            events = _chat(client, context_file="note.md", allow_write_tools=False)
            executor.assert_not_called()
        result, = _results(events)
        assert result["code"] == "write_permission_required"
        assert _state(events) == "waiting_input"
        assert calls == 1
        assert note.read_text(encoding="utf-8") == "base"
    finally:
        client.close()
        temp.cleanup()


@pytest.mark.parametrize("decision", ["approve", "deny"])
def test_reference_attachment_approval_stale_or_denied_without_provider(decision):
    client, temp = build_client()
    try:
        service = client.app.state.agent_service
        note = client.app.state.settings.library_folder / "note.md"
        note.write_text("base", encoding="utf-8")

        def provider(*_args):
            yield from _tool("write_file", {"path": "note.md", "content": "agent edit"})
            yield {"type": "tool_calls_complete"}

        service.provider_stream = provider
        first = _chat(client, attached_files=["note.md"], editable_files=[])
        result, = _results(first)
        assert result["status"] == "waiting_approval"
        assert result["approval"]["source"] == "note.md"
        assert "-base" in result["approval"]["preview"]
        assert "+agent edit" in result["approval"]["preview"]
        assert _state(first) == "waiting_approval"
        cid = _conversation(first)
        aid = result["approval"]["id"]

        version = service.documents.read("note.md")["version"]
        service.documents.save("note.md", "newer human edit", expected_version=version)
        service.provider_stream = mock.Mock(side_effect=AssertionError("no provider on decisions"))
        payload = {
            "message": "human decision",
            "conversation_id": cid,
            "approval_id": aid,
            "approval_decision": decision,
            "provider": "unavailable",
            "model": "unavailable",
        }
        completed = _events(client.post("/api/v1/agent/chat", json=payload))
        receipt, = _results(completed)
        assert receipt["approval"]["status"] == ("failed" if decision == "approve" else "denied")
        assert receipt["backup_info"] is None
        assert note.read_text(encoding="utf-8") == "newer human edit"
        repeated = _events(client.post("/api/v1/agent/chat", json=payload))
        assert _results(repeated) == [receipt]
        queried = client.get(f"/api/v1/agent/conversations/{cid}/approvals/{aid}").json()
        assert queried["approval"]["status"] == receipt["approval"]["status"]
        assert queried["backup_info"] is None
        service.provider_stream.assert_not_called()
    finally:
        client.close()
        temp.cleanup()


@pytest.mark.parametrize("backend", ["json", "database"])
def test_mixed_scope_batch_has_independent_proposals_and_deduplicates_intent(backend):
    client, temp = build_client(backend=backend)
    try:
        service = client.app.state.agent_service
        library = client.app.state.settings.library_folder
        for name in ("a.md", "b.md"):
            (library / name).write_text(name, encoding="utf-8")

        def provider(*_args):
            yield from _tool("write_file", {"path": "a.md", "content": "A"}, "a", 0)
            yield from _tool("write_file", {"path": "a.md", "content": "A"}, "same-a", 1)
            yield from _tool("write_file", {"path": "b.md", "content": "B"}, "b", 2)
            yield {"type": "tool_calls_complete"}

        service.provider_stream = provider
        origin_run = "mixed-review-run"
        events = _chat(client, context_file="a.md", run_id=origin_run)
        results = _results(events)
        proposals = [item["approval"] for item in results if item.get("approval")]
        assert len(proposals) == 2
        assert proposals[0]["reason"] == "batch_review"
        assert proposals[1]["reason"] == "unselected_resource"
        assert results[1]["code"] == "duplicate_tool_intent"
        cid = _conversation(events)
        private = service.conversations.get_raw(cid)["_proposals"][proposals[0]["id"]]
        request_id = private["origin_request_id"]
        assert service.run_journal.inspect(origin_run, request_id)["state"] == "waiting_approval"
        decision = {"message": "Approve A", "conversation_id": cid, "approval_id": proposals[0]["id"], "approval_decision": "approve"}
        service.provider_stream = mock.Mock(side_effect=AssertionError("no provider on approval"))
        assert _results(_events(client.post("/api/v1/agent/chat", json=decision)))[0]["status"] == "succeeded"
        assert (library / "a.md").read_text(encoding="utf-8") == "A"
        assert (library / "b.md").read_text(encoding="utf-8") == "b.md"
        pending = client.get(f"/api/v1/agent/conversations/{cid}/approvals/{proposals[1]['id']}").json()
        assert pending["approval"]["status"] == "pending"
        assert service.run_journal.inspect(origin_run, request_id)["state"] == "waiting_approval"
        decision_b = {**decision, "approval_id": proposals[1]["id"], "message": "Approve B"}
        assert _results(_events(client.post("/api/v1/agent/chat", json=decision_b)))[0]["status"] == "succeeded"
        assert (library / "b.md").read_text(encoding="utf-8") == "B"
        assert service.run_journal.inspect(origin_run, request_id)["state"] == "completed"
    finally:
        client.close()
        if client.app.state.database is not None:
            client.app.state.database.close()
        temp.cleanup()


def test_limits_reject_before_model_is_called():
    client, temp = build_client(settings_overrides={"max_message_chars": 8, "max_context_chars": 100})
    try:
        service = client.app.state.agent_service
        service.provider_stream = mock.Mock(side_effect=AssertionError("oversized context"))
        response = client.post("/api/v1/agent/chat", json={"message": "longer than 8", "api_key": "test"})
        assert response.status_code == 422
        events = _chat(client, message="hello")
        assert any(event["type"] == "error" and event["data"]["code"] == "context_limit_exceeded" for event in events)
        service.provider_stream.assert_not_called()
    finally:
        client.close()
        temp.cleanup()


def test_approval_query_recovers_receipt_when_conversation_save_is_interrupted():
    client, temp = build_client(raise_server_exceptions=False)
    try:
        service = client.app.state.agent_service
        repository = client.app.state.conversation_repository
        note = client.app.state.settings.library_folder / "note.md"
        note.write_text("base", encoding="utf-8")

        def provider(*_args):
            yield from _tool("write_file", {"path": "note.md", "content": "accepted"})
            yield {"type": "tool_calls_complete"}

        service.provider_stream = provider
        first = _chat(client)
        approval = _results(first)[0]["approval"]
        cid, aid = _conversation(first), approval["id"]
        decision = {"message": "Approve", "conversation_id": cid, "approval_id": aid, "approval_decision": "approve"}
        original_save = repository.save

        def disconnected_save(conversation):
            if any(
                (message.get("_tool_meta") or {}).get("resolved_approval_id") == aid
                for message in conversation["messages"]
            ):
                # All receipt persistence attempts fail after command commit.
                raise OSError("simulated disconnected conversation storage")
            return original_save(conversation)

        service.provider_stream = mock.Mock(side_effect=AssertionError("no provider on approval"))
        with mock.patch.object(repository, "save", side_effect=disconnected_save):
            client.post("/api/v1/agent/chat", json=decision)
        durable = repository.get(cid)
        pending = [
            (message.get("_tool_meta") or {})["approval"]
            for message in durable["messages"]
            if (message.get("_tool_meta") or {}).get("approval")
        ]
        assert pending[0]["status"] == "pending"
        assert note.read_text(encoding="utf-8") == "accepted"
        queried = client.get(f"/api/v1/agent/conversations/{cid}/approvals/{aid}").json()
        assert queried["approval"]["status"] == "approved"
        assert queried["status"] == "succeeded"
        assert queried["backup_group_id"]
        with mock.patch("markinote_api.modules.agent.service.execute_tool") as executor:
            replay, = _results(_events(client.post("/api/v1/agent/chat", json=decision)))
            executor.assert_not_called()
        assert replay["backup_info"] == queried["backup_info"]
        assert replay["backup_group_id"] == queried["backup_group_id"]
        assert note.read_text(encoding="utf-8") == "accepted"
    finally:
        client.close()
        temp.cleanup()


def test_approval_query_reports_live_claim_as_processing():
    client, temp = build_client()
    try:
        service = client.app.state.agent_service
        library = client.app.state.settings.library_folder
        (library / "note.md").write_text("base", encoding="utf-8")

        def provider(*_args):
            yield from _tool("write_file", {"path": "note.md", "content": "accepted"})
            yield {"type": "tool_calls_complete"}

        service.provider_stream = provider
        events = _chat(client)
        proposal = _results(events)[0]["approval"]
        cid, aid = _conversation(events), proposal["id"]
        conversation = service.conversations.get_raw(cid)
        private = conversation["_proposals"][aid]
        private["decision"] = "approve"
        service.conversations.repository.save(conversation)
        claimed, _ = service.journal.claim(
            private["command_id"], run_id=private["owner_run_id"],
            conversation_id=cid, tool_name="write_file",
        )
        assert claimed
        receipt = client.get(f"/api/v1/agent/conversations/{cid}/approvals/{aid}").json()
        assert receipt["approval"]["status"] == "processing"
        assert receipt["code"] == "command_in_progress"
        assert receipt["status"] == "waiting_input"
        assert (library / "note.md").read_text(encoding="utf-8") == "base"
    finally:
        client.close()
        temp.cleanup()


def test_disconnect_preserves_completed_step_and_closes_unstarted_tool_pair():
    client, temp = build_client()
    try:
        service = client.app.state.agent_service
        library = client.app.state.settings.library_folder
        for name in ("a.md", "b.md"):
            (library / name).write_text(name, encoding="utf-8")

        def provider(*_args):
            yield from _tool("write_file", {"path": "a.md", "content": "A"}, "a", 0)
            yield from _tool("write_file", {"path": "b.md", "content": "B"}, "b", 1)
            yield {"type": "tool_calls_complete"}

        service.provider_stream = provider
        stream = service.stream(ChatRequest(
            message="Change both notes",
            api_key="test-key",
            allow_write_tools=True,
            context_file="a.md",
            attached_files=["b.md"],
            editable_files=["b.md"],
        ), request_id="disconnect-before-second")
        try:
            _, envelope = next(stream)
            cid = envelope["data"]["id"]
            for event_type, envelope in stream:
                if event_type == "tool_result":
                    assert envelope["data"]["call_id"] == "a"
                    break
        finally:
            stream.close()
        assert (library / "a.md").read_text(encoding="utf-8") == "A"
        assert (library / "b.md").read_text(encoding="utf-8") == "b.md"
        history = service.conversations.get_raw(cid)["messages"]
        results = [message["_tool_meta"] for message in history if message.get("role") == "tool"]
        assert [(item["call_id"], item["status"]) for item in results] == [
            ("a", "succeeded"),
            ("b", "cancelled"),
        ]
    finally:
        client.close()
        temp.cleanup()
