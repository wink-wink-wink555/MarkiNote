"""End-to-end contracts for edits paused before a tool proposal exists."""
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from .test_agent_workflow_contract import _chat, _conversation, _results, _state, _tool
from .test_platform_api import build_client


@pytest.fixture(params=["json", "database"])
def workspace(request):
    client, temp = build_client(backend=request.param, settings_overrides={"ai_generate_titles": False})
    service = client.app.state.agent_service
    folder = service.settings.library_folder
    for name in ("A.md", "B.md", "C.md"):
        (folder / name).write_text("original", encoding="utf-8")
    yield client, service, folder
    client.close()
    if client.app.state.database:
        client.app.state.database.close()
    temp.cleanup()


def tasks(client, cid):
    return client.get(f"/api/v1/conversations/{cid}").json()["conversation"]["tasks"]


def propose(path):
    def provider(*_):
        yield from _tool("edit_file", {"path": path, "old_text": "original", "new_text": "reviewed"})
        yield {"type": "tool_calls_complete"}
    return provider


def test_continue_binds_original_target_and_requires_scope_review(workspace):
    client, service, folder = workspace
    service.provider_stream = Mock(side_effect=AssertionError("explicit disabled edit is local"))
    first = _chat(client, message="请将 B.md 中的 original 改为 reviewed", context_file="A.md",
                  attached_files=["B.md"], allow_write_tools=False)
    cid = _conversation(first)
    assert _state(first) == "waiting_input"
    task, = tasks(client, cid)
    assert task["targets"] == ["B.md"]
    service.provider_stream = propose("A.md")
    wrong = _chat(client, message="继续", conversation_id=cid, context_file="C.md")
    assert _state(wrong) == "waiting_input"
    assert (folder / "A.md").read_text() == "original"
    service.provider_stream = propose("B.md")
    right = _chat(client, message="继续", conversation_id=cid, context_file="C.md")
    assert _state(right) == "waiting_approval"
    aid = _results(right)[0]["approval"]["id"]
    service.provider_stream = Mock(side_effect=AssertionError("pending proposal must be reused"))
    again = _chat(client, message="继续", conversation_id=cid)
    assert _state(again) == "waiting_approval"
    assert tasks(client, cid)[0]["approval_ids"] == [aid]
    _chat(client, message="批准", conversation_id=cid, approval_id=aid, approval_decision="approve", api_key=None)
    assert tasks(client, cid) == []
    assert (folder / "B.md").read_text() == "reviewed"
    assert (folder / "C.md").read_text() == "original"


def test_text_only_edit_stops_with_action_and_question_stays_read_only(workspace):
    client, service, _ = workspace
    calls = []
    def words(_messages, tools, *_):
        calls.append([t["function"]["name"] for t in tools])
        yield {"type": "content", "content": "请确认这项修改"}
        yield {"type": "done"}
    service.provider_stream = words
    edit = _chat(client, message="请修改 B.md", context_file="A.md")
    assert _state(edit) == "waiting_input" and len(calls) == 2
    assert tasks(client, _conversation(edit))[0]["reason"] == "proposal_required"
    ask = _chat(client, message="怎样修改 B.md？先不要改。", context_file="A.md")
    assert _state(ask) == "completed" and len(calls) == 3
    assert "edit_file" not in calls[-1]
    for instruction in ("不要删除 B.md，只告诉我它是否存在", "Do not delete B.md", "B.md を削除しないで"):
        negative = _chat(client, message=instruction, intent="edit", context_file="B.md")
        assert _state(negative) == "completed" and "delete_item" not in calls[-1]


def test_repeated_successful_page_read_stops(workspace):
    client, service, _ = workspace
    calls = []
    def repeat(*_):
        calls.append(1)
        yield from _tool("read_file", {"path": "B.md"}, call_id=str(len(calls)))
        yield {"type": "tool_calls_complete"}
    service.provider_stream = repeat
    events = _chat(client, message="请修改 B.md", context_file="A.md")
    assert _state(events) == "waiting_input" and len(calls) == 2
    assert not any(r.get("approval") for r in _results(events))


def scripted(*rounds):
    calls = iter(rounds)
    def provider(*_):
        call = next(calls, None)
        if call:
            yield from _tool(*call)
            yield {"type": "tool_calls_complete"}
        else:
            yield {"type": "done"}
    return provider


def test_task_selection_revision_and_independent_conversations(workspace):
    client, service, folder = workspace
    for sub in ("one", "two"):
        (folder / sub).mkdir()
        (folder / sub / "shared.md").write_text("original")
    service.provider_stream = Mock(side_effect=AssertionError("clarification is local"))
    paused = _chat(client, message="请修改这个附件", attached_files=["one/shared.md", "two/shared.md"])
    cid = _conversation(paused)
    task, = tasks(client, cid)
    assert task["targets"] == ["one/shared.md", "two/shared.md"] and task["reason"] == "select_target"
    _chat(client, conversation_id=cid, message="Edit A.md", allow_write_tools=False)
    assert _chat(client, conversation_id=cid, message="继续")[-1]["data"]["reason"] == "choose_task"
    other = _conversation(_chat(client, message="Edit C.md", allow_write_tools=False))
    body = {"conversation_id": other, "message": "Continue", "task_id": task["id"],
            "task_revision": task["revision"], "selected_target": "two/shared.md"}
    assert client.post("/api/v1/agent/chat", json=body).status_code == 409
    body.update(conversation_id=cid, allow_write_tools=True, api_key="test", task_action="resume")
    service.provider_stream = propose("two/shared.md")
    chosen = _chat(client, **body)
    assert _state(chosen) == "waiting_approval"
    assert _results(chosen)[0]["approval"]["target"] == "two/shared.md"
    assert client.post("/api/v1/agent/chat", json=body).status_code == 409
    remaining = next(t for t in tasks(client, cid) if t["id"] != task["id"])
    _chat(client, conversation_id=cid, task_id=remaining["id"], task_revision=remaining["revision"],
          task_action="cancel", message="放弃", api_key=None)
    assert len(tasks(client, cid)) == 1 and (folder / "one/shared.md").read_text() == "original"


def test_full_frozen_preview_unicode_eof_and_empty_file(workspace):
    client, service, folder = workspace
    content = "测试💡𠮷" * 1150 + "最后一行"
    for path, body in [("new.md", content), ("empty.md", "")]:
        service.provider_stream = scripted(("create_file", {"path": path, "content": body}))
        result = _chat(client, message=f"Create {path}", intent="review")
        proposal = _results(result)[0]["approval"]
        url = f"/api/v1/agent/conversations/{_conversation(result)}/approvals/{proposal['id']}/preview"
        assert not (folder / path).exists()
        page = client.get(url).json()
        preview = page["text"]
        while page["next_offset"] is not None:
            page = client.get(url, params={"offset": page["next_offset"]}).json()
            preview += page["text"]
        assert len(preview) == page["total"] == proposal["preview_length"]
        assert (body and body in preview) or (not body and "0 bytes" in preview)
        if body:
            assert "[…]" in proposal["preview"] and "No newline at end of file" in preview
        _chat(client, conversation_id=_conversation(result), message="Approve", approval_id=proposal["id"],
              approval_decision="approve", api_key=None)
        assert (folder / path).read_bytes() == body.encode()
    service.provider_stream = scripted(("edit_file", {"path": "B.md", "old_text": "original", "new_text": "original\n"}))
    result = _chat(client, message="Edit B.md", intent="review", context_file="B.md")
    approval = _results(result)[0]["approval"]
    assert approval["requested_review"] and "No newline at end of file" in approval["preview"]
    assert "+original" in approval["preview"] and "-original" in approval["preview"]


def test_progress_can_read_other_pages_and_new_versions(workspace):
    client, service, folder = workspace
    path = folder / "B.md"
    path.write_text("one\ntwo\n", encoding="utf-8")
    rounds = iter([("B.md", 1), ("B.md", 2), ("A.md", 1), ("B.md", 1)])
    def provider(*_):
        call = next(rounds, None)
        if not call:
            yield {"type": "done"}
            return
        name, line = call
        if name == "A.md":
            path.write_text("one\nupdated second line\n", encoding="utf-8")
        yield from _tool("read_file", {"path": name, "start_line": line, "end_line": line}, call_id=f"{name}-{line}-{path.stat().st_size}")
        yield {"type": "tool_calls_complete"}
    service.provider_stream = provider
    result = _chat(client, message="Compare notes", intent="ask")
    assert _state(result) == "completed" and len(_results(result)) == 4


def test_baseline_change_disappearance_and_verified_no_change(workspace):
    client, service, folder = workspace
    first = _chat(client, message="Edit B.md", attached_files=["B.md"], allow_write_tools=False)
    cid = _conversation(first)
    original = folder / "B.md"
    original.unlink()
    assert _chat(client, message="继续", conversation_id=cid)[-1]["data"]["reason"] == "target_unavailable"
    original.write_text("new baseline")
    assert _chat(client, message="继续", conversation_id=cid)[-1]["data"]["reason"] == "review_again"
    service.provider_stream = scripted(("write_file", {"path": "B.md", "content": "new baseline"}))
    no_change = _chat(client, message="继续", conversation_id=cid)
    assert _state(no_change) == "completed"
    receipt, = _results(no_change)
    assert receipt["code"] == "no_change_required" and not receipt.get("backup_info") and not receipt.get("approval")
    assert not tasks(client, cid) and original.read_bytes() == b"new baseline"


def test_reference_and_edit_targets_have_different_roles(workspace):
    client, service, folder = workspace
    service.provider_stream = propose("A.md")
    e = _chat(client, message="参考 A.md，修改 B.md", context_file="A.md")
    assert _state(e) == "waiting_input"
    assert tasks(client, _conversation(e))[0]["targets"] == ["B.md"]
    assert (folder / "A.md").read_text() == "original"


def test_structural_requests_bind_folder_and_show_concrete_destination(workspace):
    client, service, folder = workspace
    (folder / "archive").mkdir()
    service.provider_stream = scripted(("move_item", {"source": "A.md", "target": "archive"}))
    move = _chat(client, message="Move A.md to folder `archive`", context_file="B.md", intent="review")
    receipt, = _results(move)
    assert receipt["status"] == "waiting_approval"
    assert receipt["approval"]["destination"] == "archive/A.md" and receipt["approval"]["source"] == "A.md"
    assert (folder / "A.md").is_file() and not (folder / "archive" / "A.md").exists()
    service.provider_stream = scripted(("delete_item", {"path": "archive"}))
    delete = _chat(client, message="删除目录「archive」", context_file="B.md", intent="edit")
    proposal = _results(delete)[0]["approval"]
    assert proposal["target"] == "archive" and "0 entries" in proposal["preview"]
    assert (folder / "archive").is_dir()


def test_expired_legacy_proposal_leaves_history_count(workspace, monkeypatch):
    client, service, _ = workspace
    service.provider_stream = propose("B.md")
    cid = _conversation(_chat(client, message="B.md", context_file="A.md"))
    assert tasks(client, cid)[0]["revision"] == 0
    assert client.get("/api/v1/conversations").json()["items"][0]["pending_count"] == 1
    future = datetime.now(UTC) + timedelta(days=2)
    class Future(datetime):
        @classmethod
        def now(cls, tz=None):
            return future
    monkeypatch.setattr("markinote_api.modules.conversations.tasks.datetime", Future)
    assert not tasks(client, cid)
    assert client.get("/api/v1/conversations").json()["items"][0]["pending_count"] == 0
