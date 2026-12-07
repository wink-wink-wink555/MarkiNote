from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from markinote_api.modules.conversations.repository import (
    Database,
    JsonConversationRepository,
    SqlConversationRepository,
)
from markinote_api.platform.errors import Problem

from .test_platform_api import build_client


@pytest.fixture(params=["json", "sqlite"])
def revision_repository(request, tmp_path):
    if request.param == "json":
        yield JsonConversationRepository(tmp_path / "conversations")
    else:
        database = Database(f"sqlite:///{(tmp_path / 'test.db').as_posix()}", create_schema=True)
        try:
            yield SqlConversationRepository(database)
        finally:
            database.close()


def test_revision_competition_preserves_one_complete_snapshot(revision_repository):
    repository = revision_repository
    repository.save({"id": "conversation", "title": "initial", "messages": []})
    ready = Barrier(2)

    def submit(title):
        snapshot = repository.get("conversation")
        snapshot["title"] = title
        snapshot["messages"].append({"role": "user", "content": title})
        ready.wait(5)
        try:
            repository.save(snapshot)
        except Problem as error:
            assert error.code == "conversation_revision_conflict"
            return None
        return snapshot

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(submit, "first")
        second = executor.submit(submit, "second")
        results = [first.result(10), second.result(10)]
    winners = [value for value in results if value is not None]
    assert len(winners) == 1
    persisted = repository.get("conversation")
    assert persisted["title"] == winners[0]["title"]
    assert persisted["messages"] == winners[0]["messages"]
    assert persisted["_revision"] == 2


def test_late_save_cannot_restore_deleted_conversation(revision_repository):
    repository = revision_repository
    repository.save({"id": "conversation", "title": "initial", "messages": []})
    stale = repository.get("conversation")
    assert repository.delete("conversation")
    with pytest.raises(Problem) as error:
        repository.save(stale)
    assert error.value.code == "conversation_revision_conflict"
    assert repository.get("conversation") is None


def test_corrupt_json_is_distinct_from_missing_conversation(tmp_path):
    repository = JsonConversationRepository(tmp_path)
    path = tmp_path / "note.json"
    path.write_text("{broken", encoding="utf-8")
    with pytest.raises(Problem) as error:
        repository.get("note")
    assert error.value.code == "conversation_storage_unavailable"
    assert repository.get("missing") is None
    with pytest.raises(Problem):
        repository.save({"id": "note", "messages": []})
    assert path.read_text(encoding="utf-8") == "{broken"


def test_partial_requires_current_revision_and_cannot_append_to_newer_history():
    client, temporary = build_client()
    try:
        service = client.app.state.conversation_service
        conversation = service.create("hello", "system")
        conversation_id = conversation["id"]
        path = f"/api/v1/conversations/{conversation_id}"
        revision = client.get(path).json()["conversation"]["revision"]
        assert client.post(path + "/partial", json={"content": "old"}).status_code == 428
        assert client.patch(path, json={"title": "newer"}).status_code == 200
        stale = client.post(path + "/partial", json={
            "content": "old", "expectedRevision": revision,
        })
        assert stale.status_code == 409
        detail = client.get(path).json()["conversation"]
        assert detail["messages"] == []
        assert client.post(path + "/partial", json={
            "content": "partial", "expectedRevision": detail["revision"],
        }).status_code == 200
        assert client.get(path).json()["conversation"]["messages"][0]["content"] == "partial"
    finally:
        client.close()
        temporary.cleanup()


def test_corrupt_storage_is_visible_in_content_free_diagnostics():
    client, temporary = build_client()
    try:
        repository = client.app.state.conversation_repository
        (repository.root / "broken.json").write_text("{private content", encoding="utf-8")
        response = client.get("/api/v1/conversations/_diagnostics")
        assert response.status_code == 200
        assert response.json() == {
            "backend": "json", "storage_ready": False, "invalid_count": 1,
            "issues": [{"record": "broken.json", "code": "invalid_conversation_json"}],
        }
        assert "private content" not in response.text
        assert client.get("/api/v1/conversations/broken").status_code == 503
    finally:
        client.close()
        temporary.cleanup()


@pytest.mark.parametrize(
    ("method", "path_suffix", "body"),
    [
        ("PATCH", "", {"title": "renamed"}),
        ("DELETE", "", None),
        ("POST", "/partial", {"content": "partial", "reasoning": ""}),
        (
            "POST",
            "/truncate",
            {"user_message_number": 0, "include_user_message": True},
        ),
    ],
)
def test_conversation_mutations_cannot_race_active_stream(method, path_suffix, body):
    client, temp = build_client()
    try:
        conversation = client.app.state.conversation_service.create("hello", "system")
        conversation_id = conversation["id"]
        agent = client.app.state.agent_service
        with agent.exclusive_conversation(conversation_id):
            response = client.request(
                method,
                f"/api/v1/conversations/{conversation_id}{path_suffix}",
                json=body,
            )
        assert response.status_code == 409
        assert response.json()["code"] == "conversation_busy"

        released = client.patch(
            f"/api/v1/conversations/{conversation_id}", json={"title": "released"}
        )
        assert released.status_code == 200
    finally:
        client.close()
        temp.cleanup()
