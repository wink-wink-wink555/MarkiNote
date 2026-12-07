from __future__ import annotations

import hashlib
import os

from prometheus_client import REGISTRY

from .test_platform_api import build_client


def test_document_crud_and_version_conflict():
    client, temp = build_client()
    try:
        conflicts_before = float(
            REGISTRY.get_sample_value(
                "markinote_document_conflicts_total", {"adapter": "v1"}
            )
            or 0.0
        )
        created = client.post("/api/v1/documents/files", json={"path": "", "name": "note.md", "content": "v1"})
        assert created.status_code == 200

        read = client.get("/api/v1/documents/content", params={"path": "note.md"})
        assert read.status_code == 200
        version = read.json()["version"]
        tag = read.headers["etag"]
        assert tag == f'"{hashlib.sha256(read.content).hexdigest()}"'

        saved = client.put(
            "/api/v1/documents/content",
            params={"path": "note.md"},
            headers={"If-Match": tag},
            json={"content": "v2"},
        )
        assert saved.status_code == 200
        assert saved.json()["version"] != version
        assert "etag" not in saved.headers

        conflict = client.put(
            "/api/v1/documents/content",
            params={"path": "note.md"},
            headers={"If-Match": tag},
            json={"content": "lost update"},
        )
        assert conflict.status_code == 412
        assert conflict.json()["code"] == "document_precondition_failed"
        assert REGISTRY.get_sample_value(
            "markinote_document_conflicts_total", {"adapter": "v1"}
        ) == conflicts_before + 1

        state = client.get("/api/v1/documents/state", params={"path": "note.md"}).json()["state"]
        deleted = client.delete("/api/v1/documents", params={"path": "note.md", "expectedState": state})
        assert deleted.status_code == 200
        trash = client.get("/api/v1/documents/trash")
        assert trash.status_code == 200
        assert trash.json()["items"]
    finally:
        client.close()
        temp.cleanup()


def test_document_precondition_protocol_and_representation():
    client, temp = build_client()
    try:
        params = {"path": "note.md"}
        url = "/api/v1/documents/content"
        client.post("/api/v1/documents/files", json={"name": "note.md", "content": "中文" * 1024})
        response = client.get(url, params=params, headers={"Accept-Encoding": "gzip"})
        version = response.json()["version"]
        tag = response.headers["etag"]
        assert "content-encoding" not in response.headers
        assert response.headers["etag"] == client.get(
            url, params=params, headers={"Accept-Encoding": "identity"},
        ).headers["etag"]
        for value in [tag, "W/" + tag, "*", f'"irrelevant", {tag}']:
            cached = client.get(url, params=params, headers={"If-None-Match": value})
            assert cached.status_code == 304
            assert cached.content == b""
        assert client.put(url, params=params, json={"content": "new"}).status_code == 428
        for value, code in [("W/" + tag, 412), ("*", 400), ("bad", 400), (tag + " " + tag, 400)]:
            assert client.put(
                url, params=params, headers={"If-Match": value}, json={"content": "new"},
            ).status_code == code
        assert client.put(
            url, params=params, headers={"If-Match": tag},
            json={"content": "new", "expectedVersion": "0" * 64},
        ).status_code == 400
        file = client.app.state.settings.library_folder / "note.md"
        info = file.stat()
        os.utime(file, ns=(info.st_atime_ns, info.st_mtime_ns + 2_000_000_000))
        changed = client.get(url, params=params, headers={"If-None-Match": tag})
        assert changed.status_code == 200
        assert changed.json()["version"] == version
        assert changed.headers["etag"] != tag
        assert client.put(
            url, params=params,
            headers={"If-Match": f'"old", {changed.headers["etag"]}'},
            json={"content": "new"},
        ).status_code == 200
        assert client.put(
            url, params=params, json={"content": "lost", "expectedVersion": version},
        ).status_code == 409
        current = client.get(url, params=params).json()
        assert current["content"] == "new"
        assert client.put(
            url, params=params, headers={"If-Match": "*"},
            json={"content": "newer", "expectedVersion": current["version"]},
        ).status_code == 200
    finally:
        client.close()
        temp.cleanup()


def test_structure_requires_reviewed_resource_and_rejects_changes():
    client, temp = build_client()
    try:
        base = "/api/v1/documents"
        assert client.post(base + "/folders", json={"name": "notes"}).status_code == 200
        assert client.post(base + "/folders", json={"name": "archive"}).status_code == 200
        path = {"path": "notes"}
        original = client.get(base + "/state", params=path).json()["state"]
        target_state = client.get(base + "/state", params={"path": "archive", "mode": "identity"}).json()["state"]
        assert client.delete(base, params=path).status_code == 428
        assert client.post(base + "/files", json={"path": "notes", "name": "new.md"}).status_code == 200
        assert client.delete(base, params={**path, "expectedState": original}).status_code == 409
        assert client.post(base + "/move", json={"source": "notes", "target": "archive", "expectedState": original, "expectedTargetState": target_state}).status_code == 409
        assert client.post(base + "/rename", json={"oldPath": "notes", "newName": "renamed", "expectedState": original}).status_code == 409
        current = client.get(base + "/state", params=path).json()["state"]
        assert current != original
        assert client.post(base + "/files", json={"path": "archive", "name": "other.md"}).status_code == 200
        assert client.post(base + "/move", json={"source": "notes", "target": "archive", "expectedState": current, "expectedTargetState": target_state}).status_code == 409
        refreshed_target = client.get(base + "/state", params={"path": "archive", "mode": "identity"}).json()["state"]
        assert client.post(base + "/move", json={"source": "notes", "target": "archive", "expectedState": current, "expectedTargetState": refreshed_target}).status_code == 200
        assert client.get(base + "/content", params={"path": "archive/notes/new.md"}).status_code == 200
    finally:
        client.close()
        temp.cleanup()


def test_document_path_traversal_is_rejected():
    client, temp = build_client()
    try:
        response = client.get("/api/v1/documents/content", params={"path": "../outside.md"})
        assert response.status_code == 403
        assert response.json()["code"] == "invalid_path"
    finally:
        client.close()
        temp.cleanup()


def test_upload_stops_reading_at_document_limit():
    client, temp = build_client(settings_overrides={"max_document_bytes": 4})
    try:
        response = client.post(
            "/api/v1/documents/upload",
            data={"path": ""},
            files={"file": ("large.md", b"12345", "text/markdown")},
        )
        assert response.status_code == 413
        assert response.json()["code"] == "document_capacity_exceeded"
        assert not (client.app.state.settings.library_folder / "large.md").exists()
    finally:
        client.close()
        temp.cleanup()


def test_document_search_returns_nested_files_and_bounded_metadata():
    client, temp = build_client()
    try:
        assert client.post("/api/v1/documents/folders", json={"path": "", "name": "Nested"}).status_code == 200
        assert client.post(
            "/api/v1/documents/files",
            json={"path": "Nested", "name": "Architecture.md", "content": "search target"},
        ).status_code == 200

        response = client.get("/api/v1/documents/search", params={"q": "architecture", "limit": 20})

        assert response.status_code == 200
        assert response.json() == {
            "items": [
                {
                    "name": "Architecture.md",
                    "type": "file",
                    "path": "Nested/Architecture.md",
                    "size": 13,
                    "modified": response.json()["items"][0]["modified"],
                }
            ],
            "query": "architecture",
            "total": 1,
            "truncated": False,
        }
        assert client.get("/api/v1/documents/search", params={"q": "x", "limit": 201}).status_code == 422
        assert client.get("/api/v1/documents/search", params={"q": "   "}).status_code == 400
        content = client.get("/api/v1/documents/search", params={"q": "search target", "scope": "content"})
        assert content.status_code == 200
        assert [item["path"] for item in content.json()["items"]] == ["Nested/Architecture.md"]
        assert client.get("/api/v1/documents/search", params={"q": "search target"}).json()["total"] == 0
    finally:
        client.close()
        temp.cleanup()
