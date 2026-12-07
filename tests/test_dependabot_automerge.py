"""Reconciliation tests with an in-memory GitHub API; never issue live requests."""

from __future__ import annotations

from copy import deepcopy
from typing import Any
from urllib.parse import urlencode

import pytest
from infra.ci import dependabot_automerge

REPOSITORY = "wink-wink-wink555/MarkiNote"
BOT = {"login": "dependabot[bot]", "type": "Bot", "id": 49699333}
WEB_FLOW = {"login": "web-flow", "id": 19864447}
OWNER = {"login": "wink-wink-wink555", "type": "User", "id": 1234}
BASE = "a" * 40
REPO = {"full_name": REPOSITORY, "id": 42}
CHECK_APPS = {
    "CI required": "github-actions",
    "Backend quality and tests": "github-actions",
    "Windows Python and web compatibility": "github-actions",
    "Frontend quality and tests": "github-actions",
    "OpenAPI and stream contract": "github-actions",
    "React browser smoke": "github-actions",
    "PostgreSQL migration and repository smoke": "github-actions",
    "Container build, smoke, and scan": "github-actions",
    "Dependency, secret, and configuration security": "github-actions",
    "Analyze python": "github-actions",
    "Analyze javascript-typescript": "github-actions",
    "CodeQL": "github-advanced-security",
}
MAIN_RULES = [
    {"type": "pull_request", "parameters": {"required_review_thread_resolution": True}},
    {"type": "non_fast_forward"},
    {"type": "deletion"},
    {
        "type": "required_status_checks",
        "parameters": {
            "required_status_checks": [{"context": "CI required"}],
            "strict_required_status_checks_policy": True,
            "do_not_enforce_on_create": False,
        },
    },
    {
        "type": "code_scanning",
        "parameters": {
            "code_scanning_tools": [
                {"tool": "CodeQL", "alerts_threshold": "errors", "security_alerts_threshold": "high_or_higher"}
            ],
        },
    },
]


@pytest.fixture
def automerge():
    return dependabot_automerge


@pytest.fixture(autouse=True)
def isolated_runner_environment(monkeypatch: pytest.MonkeyPatch):
    # CI itself sets these values to its own run; the fake API describes a
    # different, deliberately isolated repository revision.
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_SHA", raising=False)


def head_sha(number: int) -> str:
    return f"{number:040x}"


def workflow_path(workflow: str, head: str) -> str:
    query = urlencode({"head_sha": head, "event": "pull_request", "per_page": 10})
    return f"actions/workflows/{workflow}/runs?{query}"


def workflow_run(workflow: str, head: str) -> dict:
    return {
        "head_sha": head,
        "event": "pull_request",
        "path": f".github/workflows/{workflow}",
        "head_repository": deepcopy(REPO),
        "run_number": 6,
        "run_attempt": 1,
        "status": "completed",
        "conclusion": "success",
    }


class FakeGitHub:
    """Record every read and write rather than invoking gh or using credentials."""

    def __init__(self, *numbers: int) -> None:
        self.responses = {"rules/branches/main": deepcopy(MAIN_RULES)}
        self.candidates: list[dict] = []
        self.base_reads = [BASE]
        self.reads: list[str] = []
        self.writes: list[tuple[str, dict]] = []
        self.queued: dict[str, list[Any]] = {}
        self.manifests: dict[tuple[str, str], dict] = {}
        self.errors: dict[str, Exception] = {}
        self.merge_result = {"merged": True}
        for number in numbers:
            self.add_pr(number)

    def add_pr(self, number: int) -> None:
        head = head_sha(number)
        pr = {
            "number": number,
            "user": deepcopy(BOT),
            "state": "open",
            "draft": False,
            "head": {"sha": head, "ref": "dependabot/uv/certifi-1.2.4", "repo": deepcopy(REPO)},
            "base": {"sha": BASE, "ref": "main", "repo": deepcopy(REPO)},
            "mergeable": True,
            "mergeable_state": "clean",
            "requested_reviewers": [],
            "requested_teams": [],
            "labels": [],
            "commits": 1,
            "changed_files": 1,
        }
        self.candidates.append(deepcopy(pr))
        self.responses[f"pulls/{number}"] = pr
        self.responses[f"pulls/{number}/commits?per_page=100"] = [
            {
                "sha": head,
                "author": deepcopy(BOT),
                "committer": deepcopy(WEB_FLOW),
                "commit": {"verification": {"verified": True, "reason": "valid"}},
                "parents": [{"sha": BASE}],
            }
        ]
        self.responses[f"pulls/{number}/files?per_page=100"] = [{"filename": "uv.lock", "status": "modified"}]
        self.responses[f"dependency-graph/compare/{BASE}...{head}"] = [
            {
                "manifest": "uv.lock",
                "scope": "runtime",
                "ecosystem": "pip",
                "name": "certifi",
                "version": version,
                "change_type": change,
                "vulnerabilities": [],
            }
            for version, change in (("1.2.3", "removed"), ("1.2.4", "added"))
        ]
        self.responses[f"pulls/{number}/reviews?per_page=100"] = []
        self.responses[f"commits/{head}/check-runs?filter=latest&per_page=100"] = {
            "total_count": len(CHECK_APPS),
            "check_runs": [
                {
                    "name": name,
                    "head_sha": head,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": app},
                }
                for name, app in CHECK_APPS.items()
            ],
        }
        self.responses[f"commits/{head}/status?per_page=100"] = {
            "total_count": 1,
            "statuses": [{"state": "success"}],
        }
        for workflow in ("ci.yml", "codeql.yml"):
            self.responses[workflow_path(workflow, head)] = {"workflow_runs": [workflow_run(workflow, head)]}

    def list_open(self) -> list[dict]:
        self.reads.append("list_open")
        return deepcopy(self.candidates)

    def main_sha(self) -> str:
        self.reads.append("main_sha")
        if len(self.base_reads) > 1:
            return self.base_reads.pop(0)
        return self.base_reads[0]

    def request(self, path: str, *, body: dict | None = None):
        if body is not None:
            self.writes.append((path, deepcopy(body)))
            return deepcopy(self.merge_result)
        self.reads.append(path)
        if path in self.errors:
            raise self.errors[path]
        if self.queued.get(path):
            return deepcopy(self.queued[path].pop(0))
        return deepcopy(self.responses[path])

    def manifest(self, path: str, revision: str) -> dict:
        self.reads.append(f"manifest:{path}:{revision}")
        return deepcopy(self.manifests[(path, revision)])

    def pr(self, number: int = 7) -> dict:
        return self.responses[f"pulls/{number}"]

    def commit(self, number: int = 7) -> dict:
        return self.responses[f"pulls/{number}/commits?per_page=100"][0]

    def checks(self, number: int = 7) -> dict:
        return self.responses[f"commits/{head_sha(number)}/check-runs?filter=latest&per_page=100"]


@pytest.fixture
def api() -> FakeGitHub:
    return FakeGitHub(7)


def test_verified_bot_merges_exact_tested_sha_and_one_per_run(automerge, capsys):
    api = FakeGitHub(8, 7)

    assert automerge.reconcile(api, apply=True) == (1, 1)
    assert api.writes == [("pulls/7/merge", {"sha": head_sha(7), "merge_method": "merge"})]
    assert "pulls/8" not in api.reads
    assert api.reads.count("pulls/7") == 2
    assert api.reads.count("main_sha") == 2
    assert api.reads.count(f"commits/{head_sha(7)}/check-runs?filter=latest&per_page=100") == 2
    assert "merged the verified head" in capsys.readouterr().out


def test_dry_run_reports_all_eligible_prs_without_writes(automerge, capsys):
    api = FakeGitHub(8, 7)

    assert automerge.reconcile(api, apply=False) == (2, 0)
    assert not api.writes
    assert "pulls/7" in api.reads and "pulls/8" in api.reads
    assert "dry run" in capsys.readouterr().out


def test_stale_runner_policy_revision_never_merges(automerge, api, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_SHA", "b" * 40)

    assert automerge.reconcile(api, apply=True) == (0, 0)
    assert not api.writes


def test_current_runner_policy_revision_permits_verified_merge(automerge, api, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_SHA", BASE)

    assert automerge.reconcile(api, apply=True) == (1, 1)
    assert api.writes == [("pulls/7/merge", {"sha": head_sha(7), "merge_method": "merge"})]


def test_dry_run_from_stale_revision_remains_read_only(automerge, api, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_SHA", "b" * 40)

    assert automerge.reconcile(api, apply=False) == (1, 0)
    assert not api.writes


@pytest.mark.parametrize("revision", [None, "invalid"])
def test_missing_or_invalid_runner_policy_revision_fails_closed(automerge, api, monkeypatch, revision):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    if revision is not None:
        monkeypatch.setenv("GITHUB_SHA", revision)

    with pytest.raises(automerge.PolicyError):
        automerge.reconcile(api, apply=True)
    assert not api.writes


@pytest.mark.parametrize("author", [OWNER, {"login": "dependabot[bot]", "type": "User", "id": 49699333},
                                     {"login": "dependabot[bot]", "type": "Bot", "id": 999},
                                     {"login": "another[bot]", "type": "Bot", "id": 49699333}])
def test_human_and_other_bot_prs_are_excluded_before_detail_lookup(automerge, api, author):
    api.candidates[0]["user"] = author

    assert automerge.reconcile(api, apply=True) == (0, 0)
    assert "pulls/7" not in api.reads
    assert not api.writes


@pytest.mark.parametrize("field,value", [
    ("user", OWNER), ("draft", True), ("state", "closed"), ("mergeable", False),
    ("mergeable", None), ("mergeable_state", "blocked"), ("mergeable_state", "behind"),
    ("mergeable_state", "dirty"), ("commits", 2),
    ("requested_reviewers", [OWNER]), ("requested_teams", [{"id": 55}]),
    ("labels", [{"name": "No-Automerge"}]), ("labels", [{"name": "hold"}]),
])
def test_ineligible_pr_state_holds_without_writes(automerge, api, field, value):
    api.pr()[field] = value

    assert automerge.reconcile(api, apply=True) == (0, 0)
    assert not api.writes


@pytest.mark.parametrize("side,field,value", [
    ("head", "repo", {"full_name": "example/MarkiNote", "id": 15}),
    ("head", "repo", {"full_name": REPOSITORY, "id": 15}),
    ("base", "repo", {"full_name": "example/other", "id": 42}),
    ("base", "ref", "develop"),
    ("base", "sha", "b" * 40),
    ("head", "ref", "dependabot/docker/nginx-1.30.9"),
    ("head", "ref", "dependabot/github_actions/actions-checkout-5"),
    ("head", "sha", "invalid"),
])
def test_unapproved_repository_branch_or_ecosystem_held(automerge, api, side, field, value):
    api.pr()[side][field] = value

    assert automerge.reconcile(api, apply=True) == (0, 0)
    assert not api.writes


@pytest.mark.parametrize("field,value", [
    ("author", OWNER), ("committer", OWNER), ("sha", "b" * 40),
    ("parents", [{"sha": "b" * 40}]), ("parents", [{"sha": BASE}, {"sha": "b" * 40}]),
    ("commit", {"verification": {"verified": False, "reason": "unsigned"}}),
    ("commit", {"verification": {"verified": True, "reason": "unknown_key"}}),
])
def test_nonbot_unverified_or_mismatched_commit_held(automerge, api, field, value):
    api.commit()[field] = value

    assert automerge.reconcile(api, apply=True) == (0, 0)
    assert not api.writes


@pytest.mark.parametrize("configuration", ["missing", "incomplete", "duplicate", "failure", "pending", "skipped", "wrong_sha", "wrong_app"])
def test_missing_failed_or_untrusted_checks_hold(automerge, api, configuration):
    checks = api.checks()
    rows = checks["check_runs"]
    if configuration == "missing":
        rows.pop()
        checks["total_count"] -= 1
    elif configuration == "incomplete":
        checks["total_count"] += 1
    elif configuration == "duplicate":
        rows.append(deepcopy(rows[0]))
        checks["total_count"] += 1
    elif configuration == "failure":
        rows[0]["conclusion"] = "failure"
    elif configuration == "pending":
        rows[0].update(status="in_progress", conclusion=None)
    elif configuration == "skipped":
        rows[0]["conclusion"] = "skipped"
    elif configuration == "wrong_sha":
        rows[0]["head_sha"] = "b" * 40
    elif configuration == "wrong_app":
        rows[0]["app"]["slug"] = "unknown"

    assert automerge.reconcile(api, apply=True) == (0, 0)
    assert not api.writes


@pytest.mark.parametrize("state", ["failure", "pending", "error"])
def test_legacy_commit_status_must_also_succeed(automerge, api, state):
    api.responses[f"commits/{head_sha(7)}/status?per_page=100"]["statuses"][0]["state"] = state

    assert automerge.reconcile(api, apply=True) == (0, 0)
    assert not api.writes


@pytest.mark.parametrize("workflow", ["ci.yml", "codeql.yml"])
def test_missing_workflow_held(automerge, api, workflow):
    api.responses[workflow_path(workflow, head_sha(7))]["workflow_runs"] = []

    assert automerge.reconcile(api, apply=True) == (0, 0)
    assert not api.writes


@pytest.mark.parametrize("workflow", ["ci.yml", "codeql.yml"])
@pytest.mark.parametrize("change", [
    {"conclusion": "failure"}, {"status": "in_progress", "conclusion": None}, {"head_sha": "b" * 40},
    {"event": "push"}, {"path": ".github/workflows/other.yml"}, {"head_repository": {"full_name": "other/MarkiNote"}},
])
def test_latest_workflow_must_match_and_succeed_despite_older_success(automerge, api, workflow, change):
    runs = api.responses[workflow_path(workflow, head_sha(7))]["workflow_runs"]
    latest = deepcopy(runs[0])
    latest.update(run_attempt=2, **change)
    runs.insert(0, latest)

    assert automerge.reconcile(api, apply=True) == (0, 0)
    assert not api.writes


def test_successful_latest_workflow_after_failed_run_is_eligible(automerge, api):
    runs = api.responses[workflow_path("ci.yml", head_sha(7))]["workflow_runs"]
    old = deepcopy(runs[0])
    old.update(run_number=5, conclusion="failure")
    runs.append(old)

    assert automerge.reconcile(api, apply=False) == (1, 0)
    assert not api.writes


def test_requested_changes_hold(automerge, api):
    api.responses["pulls/7/reviews?per_page=100"] = [{"state": "CHANGES_REQUESTED", "user": OWNER}]

    assert automerge.reconcile(api, apply=True) == (0, 0)
    assert not api.writes


def test_review_added_after_evaluation_never_merges(automerge, api):
    api.queued["pulls/7/reviews?per_page=100"] = [
        [],
        [{"state": "CHANGES_REQUESTED", "user": OWNER}],
    ]

    assert automerge.reconcile(api, apply=True)[1] == 0
    assert not api.writes


def test_npm_patch_checks_manifest_ranges_in_addition_to_lock_diff(automerge, api):
    manifest = "apps/web/package.json"
    lock = "apps/web/package-lock.json"
    api.pr()["head"]["ref"] = "dependabot/npm_and_yarn/apps/web/dompurify-3.5.1"
    api.pr()["changed_files"] = 2
    api.responses["pulls/7/files?per_page=100"] = [
        {"filename": lock, "status": "modified"}, {"filename": manifest, "status": "modified"}
    ]
    api.responses[f"dependency-graph/compare/{BASE}...{head_sha(7)}"] = [
        {
            "manifest": lock, "scope": "runtime", "ecosystem": "npm", "name": "dompurify",
            "version": version, "change_type": change, "vulnerabilities": [],
        }
        for version, change in (("3.5.0", "removed"), ("3.5.1", "added"))
    ]
    api.manifests[(manifest, BASE)] = {"name": "web", "dependencies": {"dompurify": "^3.5.0"}}
    api.manifests[(manifest, head_sha(7))] = {"name": "web", "dependencies": {"dompurify": "^3.5.1"}}

    assert automerge.reconcile(api, apply=False) == (1, 0)
    assert not api.writes
    api.manifests[(manifest, head_sha(7))]["dependencies"]["dompurify"] = "^4.0.0"
    assert automerge.reconcile(api, apply=True) == (0, 0)
    assert not api.writes


@pytest.mark.parametrize("filename", ["Dockerfile.web", ".github/workflows/ci.yml", "pyproject.toml", "README.md"])
def test_updates_to_manual_review_paths_are_held(automerge, api, filename):
    api.pr()["changed_files"] = 2
    api.responses["pulls/7/files?per_page=100"].append({"filename": filename, "status": "modified"})

    assert automerge.reconcile(api, apply=True) == (0, 0)
    assert not api.writes


def test_review_dismissal_clears_requested_changes(automerge, api):
    api.responses["pulls/7/reviews?per_page=100"] = [
        {"state": "CHANGES_REQUESTED", "user": OWNER},
        {"state": "DISMISSED", "user": OWNER},
    ]

    assert automerge.reconcile(api, apply=False) == (1, 0)
    assert not api.writes


def test_base_changed_after_evaluation_never_merges(automerge, api):
    api.base_reads.append("b" * 40)

    assert automerge.reconcile(api, apply=True)[1] == 0
    assert not api.writes


def test_head_changed_after_evaluation_never_merges(automerge, api):
    changed = deepcopy(api.pr())
    changed["head"]["sha"] = "b" * 40
    api.queued["pulls/7"] = [deepcopy(api.pr()), changed]

    assert automerge.reconcile(api, apply=True)[1] == 0
    assert not api.writes


def test_hold_added_after_evaluation_never_merges(automerge, api):
    changed = deepcopy(api.pr())
    changed["labels"].append({"name": "manual-review"})
    api.queued["pulls/7"] = [deepcopy(api.pr()), changed]

    assert automerge.reconcile(api, apply=True)[1] == 0
    assert not api.writes


def test_check_failure_after_evaluation_never_merges(automerge, api):
    changed = deepcopy(api.checks())
    changed["check_runs"][0]["conclusion"] = "failure"
    path = f"commits/{head_sha(7)}/check-runs?filter=latest&per_page=100"
    api.queued[path] = [deepcopy(api.checks()), changed]

    assert automerge.reconcile(api, apply=True)[1] == 0
    assert not api.writes


@pytest.mark.parametrize("mutation", ["missing_all", "no_required_ci", "no_strict", "no_codeql", "weak_codeql"])
def test_absent_or_weakened_main_protection_stops_before_merge(automerge, api, mutation):
    rules = api.responses["rules/branches/main"]
    if mutation == "missing_all":
        rules.clear()
    elif mutation == "no_required_ci":
        rules[3]["parameters"]["required_status_checks"].clear()
    elif mutation == "no_strict":
        rules[3]["parameters"]["strict_required_status_checks_policy"] = False
    elif mutation == "no_codeql":
        rules.pop()
    elif mutation == "weak_codeql":
        rules[4]["parameters"]["code_scanning_tools"][0]["security_alerts_threshold"] = "critical"

    with pytest.raises(automerge.PolicyError):
        automerge.reconcile(api, apply=True)
    assert "pulls/7" not in api.reads
    assert not api.writes


def test_branch_protection_changed_after_evaluation_never_merges(automerge, api):
    weakened = deepcopy(MAIN_RULES)
    weakened[3]["parameters"]["strict_required_status_checks_policy"] = False
    api.queued["rules/branches/main"] = [deepcopy(MAIN_RULES), weakened]

    assert automerge.reconcile(api, apply=True)[1] == 0
    assert not api.writes


def test_api_failure_while_reading_dependency_graph_fails_closed(automerge, api):
    path = f"dependency-graph/compare/{BASE}...{head_sha(7)}"
    api.errors[path] = automerge.GitHubError("simulated API outage")

    with pytest.raises(automerge.GitHubError):
        automerge.reconcile(api, apply=True)
    assert not api.writes


def test_merge_rejected_by_github_is_not_reported_as_success(automerge, api):
    api.merge_result = {"merged": False}

    with pytest.raises(automerge.GitHubError):
        automerge.reconcile(api, apply=True)
    assert api.writes == [("pulls/7/merge", {"sha": head_sha(7), "merge_method": "merge"})]
