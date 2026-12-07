"""Contract tests for fail-closed, Dependabot version and path policy."""

from __future__ import annotations

from copy import deepcopy

import pytest
from infra.ci.dependabot_policy import PolicyError, validate_dependency_changes, validate_files, validate_npm_manifest

UV_LOCK = "uv.lock"
WEB_LOCK = "apps/web/package-lock.json"
WEB_MANIFEST = "apps/web/package.json"
CLIENT_LOCK = "packages/api-client/package-lock.json"
CLIENT_MANIFEST = "packages/api-client/package.json"


def file_change(filename: str, status: str = "modified") -> dict:
    return {"filename": filename, "status": status}


def pair(name: str, before: str, after: str, manifest: str = UV_LOCK, scope: str = "runtime") -> list[dict]:
    shared = {"manifest": manifest, "scope": scope, "ecosystem": "pip" if manifest == UV_LOCK else "npm", "name": name}
    return [
        {**shared, "change_type": "removed", "version": before},
        {**shared, "change_type": "added", "version": after},
    ]


@pytest.mark.parametrize("paths,locks", [
    ([UV_LOCK], {UV_LOCK}),
    ([WEB_LOCK], {WEB_LOCK}),
    ([CLIENT_LOCK], {CLIENT_LOCK}),
    ([WEB_LOCK, WEB_MANIFEST], {WEB_LOCK}),
    ([CLIENT_MANIFEST, CLIENT_LOCK], {CLIENT_LOCK}),
    ([WEB_LOCK, WEB_MANIFEST, CLIENT_LOCK, CLIENT_MANIFEST, UV_LOCK], {WEB_LOCK, CLIENT_LOCK, UV_LOCK}),
])
def test_exact_allowed_files(paths: list[str], locks: set[str]) -> None:
    assert validate_files([file_change(path) for path in paths]) == locks


@pytest.mark.parametrize("paths", [
    [], [WEB_MANIFEST], [CLIENT_MANIFEST], [UV_LOCK, WEB_MANIFEST],
    [CLIENT_LOCK, WEB_MANIFEST], [WEB_LOCK, CLIENT_MANIFEST], [UV_LOCK, UV_LOCK],
    [UV_LOCK, "pyproject.toml"], [WEB_LOCK, "README.md"], [WEB_LOCK, "Dockerfile.web"],
    [WEB_LOCK, ".github/workflows/ci.yml"], [WEB_LOCK, "infra/ci/dependabot_policy.py"],
    ["apps/web/package-lock.json.bak"], ["packages/other/package-lock.json"],
])
def test_disallowed_files(paths: list[str]) -> None:
    with pytest.raises(PolicyError):
        validate_files([file_change(path) for path in paths])


@pytest.mark.parametrize("record", [
    None, {}, {"filename": UV_LOCK}, {"status": "modified"},
    file_change(UV_LOCK, "added"), file_change(UV_LOCK, "removed"),
    file_change(UV_LOCK, "renamed"), file_change(UV_LOCK, "copied"),
    {**file_change(UV_LOCK), "previous_filename": "old.lock"},
])
def test_disallowed_file_status_or_missing_metadata(record: dict) -> None:
    with pytest.raises(PolicyError):
        validate_files([record])


@pytest.mark.parametrize("name,before,after,manifest", [
    ("certifi", "2026.6.17", "2026.10.19", UV_LOCK),
    ("markdown", "3.11", "3.11.4", UV_LOCK),
    ("markdown", "3.11", "3.12", UV_LOCK),
    ("fastapi", "0.165.1", "0.165.2", UV_LOCK),
    ("requests", "2.32.1", "2.32.2", UV_LOCK),
    ("dompurify", "3.4.16", "3.5.0", WEB_LOCK),
    ("@codemirror/view", "6.43.6", "6.44.0", WEB_LOCK),
    ("@types/node", "22.3.1", "22.4.0", CLIENT_LOCK),
    ("react", "19.3.1", "19.3.2", WEB_LOCK),
    ("some-package", "0.0.1", "0.0.2", WEB_LOCK),
])
def test_stable_patch_and_named_minor_accepted(name: str, before: str, after: str, manifest: str) -> None:
    validate_dependency_changes(pair(name, before, after, manifest), {manifest})


@pytest.mark.parametrize("name,before,after,manifest", [
    ("fastapi", "0.165.1", "0.166.0", UV_LOCK),
    ("fastapi", "0.165.1", "1.0.0", UV_LOCK),
    ("markdown", "3.11.4", "4.0.0", UV_LOCK),
    ("requests", "2.32.1", "2.33.0", UV_LOCK),
    ("requests", "2.32.1", "2.32.0", UV_LOCK),
    ("requests", "2.32.1", "2.32.1", UV_LOCK),
    ("requests", "2.32", "2.32.0", UV_LOCK),
    ("opentelemetry-instrumentation", "0.66b0", "0.66b3", UV_LOCK),
    ("types-markdown", "3.10.2.20260712", "3.11.4.20261128", UV_LOCK),
    ("markdown", "3.11.4", "3.11.5rc1", UV_LOCK),
    ("markdown", "3.11.4", "3.11.5.post1", UV_LOCK),
    ("markdown", "3.11.4", "03.11.5", UV_LOCK),
    ("markdown", "3.11.4", "3.11.5+local", UV_LOCK),
    ("markdown", "3.11.4", "3.11.5 ", UV_LOCK),
    ("@codemirror/view", "0.1.1", "0.2.0", WEB_LOCK),
    ("react", "19.3.1", "19.4.0", WEB_LOCK),
    ("react", "19.3.1", "19.3.2-beta.1", WEB_LOCK),
    ("react", "19.3.1", "19.4", WEB_LOCK),
    ("certifi", "1.0.0", "1.1.0", WEB_LOCK),  # Allowlist is ecosystem-specific.
    ("dompurify", "3.4.16", "3.5.0", UV_LOCK),
    ("bad name", "1.0.0", "1.0.1", WEB_LOCK),
])
def test_risky_version_rejected(name: str, before: str, after: str, manifest: str) -> None:
    with pytest.raises(PolicyError):
        validate_dependency_changes(pair(name, before, after, manifest), {manifest})


def test_grouped_changes_need_every_pair_and_every_lock() -> None:
    python_changes = pair("markdown", "3.11", "3.11.4")
    web_changes = pair("dompurify", "3.4.16", "3.5.0", WEB_LOCK)
    client_changes = pair("@types/node", "22.1.0", "22.2.0", CLIENT_LOCK, "development")
    all_changes = python_changes + web_changes + client_changes
    validate_dependency_changes(all_changes, {UV_LOCK, WEB_LOCK, CLIENT_LOCK})
    with pytest.raises(PolicyError):
        validate_dependency_changes(all_changes, {UV_LOCK, WEB_LOCK})
    with pytest.raises(PolicyError):
        validate_dependency_changes(python_changes, {UV_LOCK, WEB_LOCK})
    with pytest.raises(PolicyError):
        validate_dependency_changes(all_changes + pair("obug", "2.2.1", "3.0.0", WEB_LOCK), {UV_LOCK, WEB_LOCK, CLIENT_LOCK})


@pytest.mark.parametrize("field", ["manifest", "ecosystem", "scope", "name", "version", "change_type"])
def test_missing_graph_fields_rejected(field: str) -> None:
    rows = pair("markdown", "3.11", "3.11.4")
    del rows[1][field]
    with pytest.raises(PolicyError):
        validate_dependency_changes(rows, {UV_LOCK})


@pytest.mark.parametrize("field,value", [
    ("manifest", WEB_LOCK), ("ecosystem", "npm"), ("scope", "development"),
    ("scope", "unknown"), ("change_type", "modified"), ("name", "other-package"),
    ("version", 3.12), ("version", None), ("name", ""),
])
def test_unknown_graph_fields_and_unpaired_scope_rejected(field: str, value: object) -> None:
    rows = pair("markdown", "3.11", "3.11.4")
    rows[1][field] = value
    with pytest.raises(PolicyError):
        validate_dependency_changes(rows, {UV_LOCK})


def test_graph_unpaired_duplicate_empty_or_unknown_rejected() -> None:
    rows = pair("markdown", "3.11", "3.11.4")
    for changes in ([], rows[:1], rows[1:], [*rows, rows[0]], [*rows, rows[1]], [None]):
        with pytest.raises(PolicyError):
            validate_dependency_changes(changes, {UV_LOCK})
    for locks in (set(), {"Dockerfile.api"}, {WEB_LOCK}):
        with pytest.raises(PolicyError):
            validate_dependency_changes(rows, locks)


@pytest.mark.parametrize("severity", ["high", "critical"])
def test_new_high_vulnerability_rejected_but_removed_advisory_allowed(severity: str) -> None:
    rows = pair("markdown", "3.11", "3.11.4")
    rows[0]["vulnerabilities"] = [{"severity": severity}]
    rows[1]["vulnerabilities"] = []
    validate_dependency_changes(rows, {UV_LOCK})
    rows[1]["vulnerabilities"] = [{"severity": severity}]
    with pytest.raises(PolicyError):
        validate_dependency_changes(rows, {UV_LOCK})


@pytest.mark.parametrize("vulnerabilities", [None, {}, [None], [{}], [{"severity": "unknown"}]])
def test_malformed_graph_vulnerabilities_rejected(vulnerabilities: object) -> None:
    rows = pair("markdown", "3.11", "3.11.4")
    rows[1]["vulnerabilities"] = vulnerabilities
    with pytest.raises(PolicyError):
        validate_dependency_changes(rows, {UV_LOCK})


def test_npm_manifest_allows_only_existing_stable_ranges() -> None:
    before = {
        "name": "markinote-web", "scripts": {"test": "vitest run"},
        "dependencies": {"dompurify": "^3.4.16", "react": "~19.3.1", "local-lib": "file:../local-lib"},
        "devDependencies": {"@types/node": "22.3.1"},
    }
    after = deepcopy(before)
    after["dependencies"]["dompurify"] = "^3.5.0"
    after["dependencies"]["react"] = "~19.3.2"
    after["devDependencies"]["@types/node"] = "22.4.0"
    validate_npm_manifest(before, after)


@pytest.mark.parametrize("value", ["~3.4.17", "3.4.17", "^4.0.0", "^3.4.15", "^3.4.16", "^3.5.0-rc.1", "^3.5", "file:../dompurify", ">=3.4.17", "^3.4.17 || ^4.0.0", None])
def test_npm_manifest_nonmatching_operator_and_risky_range_rejected(value: object) -> None:
    before = {"dependencies": {"dompurify": "^3.4.16"}}
    after = {"dependencies": {"dompurify": value}}
    with pytest.raises(PolicyError):
        validate_npm_manifest(before, after)


@pytest.mark.parametrize("after", [
    {"dependencies": {"dompurify": "^3.4.17", "another-package": "^1.0.0"}},
    {"dependencies": {}},
    {"dependencies": {"dompurify": "^3.4.17"}, "devDependencies": {}},
    {"dependencies": {"dompurify": "^3.4.17"}, "scripts": {"test": "vitest run"}},
    {"dependencies": {"dompurify": "^3.4.17"}, "overrides": {}},
    {"dependencies": ["dompurify"]},
])
def test_npm_manifest_shape_or_package_names_rejected(after: dict) -> None:
    with pytest.raises(PolicyError):
        validate_npm_manifest({"dependencies": {"dompurify": "^3.4.16"}}, after)


def test_npm_manifest_unchanged_dependency_scope_or_script_still_fails() -> None:
    before = {"dependencies": {"dompurify": "^3.4.16"}, "scripts": {"test": "vitest run"}, "private": True}
    after = deepcopy(before)
    after["dependencies"]["dompurify"] = "^3.4.17"
    after["scripts"]["test"] = "vitest run --coverage"
    with pytest.raises(PolicyError):
        validate_npm_manifest(before, after)
    after = deepcopy(before)
    after["dependencies"]["dompurify"] = "^3.4.17"
    after["private"] = False
    with pytest.raises(PolicyError):
        validate_npm_manifest(before, after)
