"""Message-targeted truncation retains approval history and exact file state."""
from __future__ import annotations

import pytest

from .test_agent_workflow_contract import _chat, _conversation, _results, _state, _tool
from .test_conversation_rollback_saga import _modify, _tool_message
from .test_platform_api import build_client


@pytest.fixture(params=["json", "database"])
def workspace(request):
    client, temporary = build_client(backend=request.param, settings_overrides={"ai_generate_titles": False})
    try:
        yield client
    finally:
        client.close()
        if client.app.state.database:
            client.app.state.database.close()
        temporary.cleanup()


def _detail(client, path):
    response = client.get(path)
    assert response.status_code == 200
    return response.json()["conversation"]


def _truncate(client, path, message_id, revision, *, include_user_message=True):
    return client.post(
        path + "/truncate",
        json={
            "message_id": message_id,
            "expected_revision": revision,
            "include_user_message": include_user_message,
        },
    )


def _ordinary_message(content: str, stored_id: str | None) -> dict:
    message = {"role": "user", "content": content}
    if stored_id is not None:
        message.update(_message_id=stored_id, _message_kind="message")
    return message


@pytest.mark.parametrize("legacy", [True, False])
@pytest.mark.parametrize("include_user_message", [True, False])
@pytest.mark.parametrize("selector", ["message_id", "legacy_revision"])
def test_truncate_after_approval_uses_exact_user_message(workspace, legacy, include_user_message, selector):
    service = workspace.app.state.conversation_service
    repo = service.repository
    manager = workspace.app.state.backup_manager
    conversation = service.create("Message identity", "system")
    cid = conversation["id"]
    path = f"/api/v1/conversations/{cid}"
    group = manager.create_operation_group(cid)
    kept_file = manager.library_dir / "kept.md"
    removed_file = manager.library_dir / "removed.md"
    kept_file.write_text("first", encoding="utf-8")
    removed_file.write_text("second", encoding="utf-8")
    kept_operation = _modify(manager, group, kept_file.name, "first accepted")
    removed_operation = _modify(manager, group, removed_file.name, "second accepted")
    manager.complete_operation_group(group)

    first = _ordinary_message("Edit first note", None if legacy else "first")
    approval = {
        "role": "user",
        "content": "Approve first change",
        "_scope": {
            "write_enabled": False, "intent": "auto", "editable_files": [],
            "writable_directories": [], "fresh_context": False, "run_id": "approval-run",
            "reason": "approval_decision", "approval_id": "proposal",
        },
    }
    if not legacy:
        approval.update(_message_id="decision", _message_kind="approval_decision")
    target = _ordinary_message("Edit second note", None if legacy else "second")
    conversation["messages"].extend([
        first, approval, _tool_message(group, kept_operation),
        target, _tool_message(group, removed_operation),
    ])
    repo.save(conversation)
    before = _detail(workspace, path)
    users = [message for message in before["messages"] if message["role"] == "user"]
    ids = [message["message_id"] for message in users]
    assert len(set(ids)) == 3 and all(ids)
    assert [message["message_kind"] for message in users] == ["message", "approval_decision", "message"]
    if not legacy:
        assert ids == ["first", "decision", "second"]

    # Repeated reads, renaming, or appending do not change retained IDs.
    assert _detail(workspace, path) == before
    assert workspace.patch(path, json={"title": "Renamed"}).status_code == 200
    newer = _detail(workspace, path)
    assert newer["revision"] > before["revision"]
    assert [message["message_id"] for message in newer["messages"] if message["role"] == "user"] == ids
    stale = _truncate(workspace, path, ids[-1], before["revision"])
    assert stale.status_code == 409 and stale.json()["code"] == "conversation_revision_conflict"
    missing_revision = workspace.post(path + "/truncate", json={"message_id": ids[-1]})
    assert missing_revision.status_code == 428
    invalid_target = _truncate(workspace, path, ids[1], newer["revision"])
    assert invalid_target.status_code == 422 and invalid_target.json()["code"] == "approval_decision_not_editable"
    # An old client relying on the visible-message ordinal cannot identify
    # the correct operation when decisions were omitted by its live UI.
    unsafe_ordinal = workspace.post(path + "/truncate", json={"user_message_number": 1})
    assert unsafe_ordinal.status_code == 428
    unknown = _truncate(workspace, path, "no-longer-present", newer["revision"])
    assert unknown.status_code == 409 and unknown.json()["code"] == "conversation_message_changed"
    assert kept_file.read_text(encoding="utf-8") == "first accepted"
    assert removed_file.read_text(encoding="utf-8") == "second accepted"
    assert _detail(workspace, path) == newer

    if selector == "message_id":
        response = _truncate(workspace, path, ids[-1], newer["revision"], include_user_message=include_user_message)
    else:
        # A revision-aware legacy caller still uses the original total user
        # sequence, so number 2 includes the persisted approval decision.
        response = workspace.post(path + "/truncate", json={
            "user_message_number": 2,
            "expected_revision": newer["revision"],
            "include_user_message": include_user_message,
        })
    assert response.status_code == 200 and response.json()["committed"]
    assert kept_file.read_text(encoding="utf-8") == "first accepted"
    assert removed_file.read_text(encoding="utf-8") == "second"
    retained = _detail(workspace, path)
    expected_ids = ids[:2] if include_user_message else ids
    assert [message["message_id"] for message in retained["messages"] if message["role"] == "user"] == expected_ids
    assert response.json()["revision"] == retained["revision"] > newer["revision"]
    assert retained["messages"][2]["tool_meta"]["backup_info"]["operation_index"] == kept_operation
    retry = _truncate(workspace, path, ids[-1], newer["revision"])
    assert retry.status_code == 409
    assert _detail(workspace, path) == retained


def test_legacy_ordinal_truncates_unambiguous_history(workspace):
    service = workspace.app.state.conversation_service
    conversation = service.create("Legacy messages", "system")
    cid = conversation["id"]
    path = f"/api/v1/conversations/{cid}"
    conversation["messages"].extend([
        {"role": "user", "content": "First question"},
        {"role": "assistant", "content": "An answer"},
        {"role": "user", "content": "Second question"},
        {"role": "assistant", "content": "Another answer"},
    ])
    service.repository.save(conversation)
    before = _detail(workspace, path)
    response = workspace.post(path + "/truncate", json={"user_message_number": 1})
    assert response.status_code == 200
    assert _detail(workspace, path)["messages"] == before["messages"][:2]


def test_message_selectors_cannot_cross_conversations_or_be_combined(workspace):
    service = workspace.app.state.conversation_service
    paths = []
    for title in ("One conversation", "Another conversation"):
        conversation = service.create(title, "system")
        conversation["messages"].append({"role": "user", "content": "The same question"})
        service.repository.save(conversation)
        paths.append(f"/api/v1/conversations/{conversation['id']}")
    first, another = [_detail(workspace, path) for path in paths]
    message_id = first["messages"][0]["message_id"]
    assert message_id != another["messages"][0]["message_id"]
    response = _truncate(workspace, paths[1], message_id, another["revision"])
    assert response.status_code == 409
    assert _detail(workspace, paths[1]) == another
    ambiguous = workspace.post(paths[0] + "/truncate", json={
        "message_id": message_id, "user_message_number": 0, "expected_revision": first["revision"],
    })
    assert ambiguous.status_code == 422


@pytest.mark.parametrize("decision", ["approve", "deny"])
@pytest.mark.parametrize("legacy_prefix", [True, False])
def test_agent_decision_replay_then_message_truncation(workspace, decision, legacy_prefix):
    agent = workspace.app.state.agent_service
    repository = workspace.app.state.conversation_repository
    library = workspace.app.state.settings.library_folder
    first_note = library / "first.md"
    second_note = library / "second.md"
    first_note.write_text("first version", encoding="utf-8")
    second_note.write_text("second version", encoding="utf-8")

    def provider_for(note, before, after):
        def provider(messages, _tools, *_args):
            if messages[-1]["role"] == "tool":
                yield {"type": "content", "content": "Finished."}
                yield {"type": "done"}
                return
            yield from _tool(
                "edit_file", {"path": note.name, "old_text": before, "new_text": after}
            )
            yield {"type": "tool_calls_complete"}
        return provider

    agent.provider_stream = provider_for(first_note, "first version", "first accepted")
    proposal_events = _chat(workspace, message="Change first.md from first version to first accepted.",
                            context_file="first.md", intent="review")
    assert _state(proposal_events) == "waiting_approval"
    proposal, = _results(proposal_events)
    aid = proposal["approval"]["id"]
    cid = _conversation(proposal_events)
    path = f"/api/v1/conversations/{cid}"
    initial = _detail(workspace, path)
    original_user = next(message for message in initial["messages"] if message["role"] == "user")
    accepted = next(event["data"] for event in proposal_events if event["type"] == "conversation_id")
    assert accepted["message_id"] == original_user["message_id"]
    assert accepted["message_kind"] == original_user["message_kind"] == "message"

    def no_provider(*_args):
        raise AssertionError("Exact decisions and retries do not call the model")

    agent.provider_stream = no_provider
    receipt_events = _chat(workspace, message=decision.title(), conversation_id=cid,
                           approval_id=aid, approval_decision=decision, api_key=None)
    receipt, = _results(receipt_events)
    assert receipt["approval"]["status"] == ("approved" if decision == "approve" else "denied")
    committed = _detail(workspace, path)
    decisions = [message for message in committed["messages"] if message.get("message_kind") == "approval_decision"]
    assert len(decisions) == 1
    assert decisions[0]["scope"]["approval_id"] == aid
    retry_events = _chat(workspace, message=decision.title(), conversation_id=cid,
                         approval_id=aid, approval_decision=decision, api_key=None)
    assert _results(retry_events) == [receipt]
    assert _detail(workspace, path)["messages"] == committed["messages"]
    expected_first_text = "first accepted" if decision == "approve" else "first version"
    assert first_note.read_text(encoding="utf-8") == expected_first_text

    if legacy_prefix:
        # Emulate a conversation written before stable user IDs were stored.
        value = repository.get(cid)
        for message in value["messages"]:
            message.pop("_message_id", None)
            message.pop("_message_kind", None)
        repository.save(value)
    prefix = _detail(workspace, path)
    prefix_ids = [message["message_id"] for message in prefix["messages"] if message["role"] == "user"]
    assert len(prefix_ids) == len(set(prefix_ids)) == 2

    agent.provider_stream = provider_for(second_note, "second version", "second accepted")
    subsequent = _chat(workspace, message="Change second.md from second version to second accepted.",
                       context_file="second.md", conversation_id=cid, intent="edit")
    assert _state(subsequent) == "completed"
    accepted = next(event["data"] for event in subsequent if event["type"] == "conversation_id")
    done = next(event["data"] for event in subsequent if event["type"] == "done")
    current = _detail(workspace, path)
    assert done["message_id"] == accepted["message_id"]
    ordinary_ids = [message["message_id"] for message in current["messages"] if message["role"] == "user"]
    assert ordinary_ids == [*prefix_ids, done["message_id"]]
    assert done["revision"] == current["revision"]
    assert second_note.read_text(encoding="utf-8") == "second accepted"

    # The new message follows a persisted approval decision, so its
    # visible chat position cannot be used as a stored user ordinal.
    response = _truncate(workspace, path, done["message_id"], done["revision"])
    assert response.status_code == 200 and response.json()["committed"]
    final = _detail(workspace, path)
    assert final["messages"] == prefix["messages"]
    assert final["revision"] == response.json()["revision"]
    assert first_note.read_text(encoding="utf-8") == expected_first_text
    assert second_note.read_text(encoding="utf-8") == "second version"
