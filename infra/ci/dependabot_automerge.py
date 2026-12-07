"""Reconcile trusted Dependabot PRs after their exact head has passed CI."""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
from typing import Any
from urllib.parse import urlencode

from infra.ci.dependabot_policy import PolicyError, validate_dependency_changes, validate_files, validate_npm_manifest

REPOSITORY = "wink-wink-wink555/MarkiNote"
BOT_ID = 49699333
GITHUB_COMMITTER_ID = 19864447
HOLD_LABELS = {"hold", "do-not-merge", "no-automerge", "manual-review", "needs-review"}
EXPECTED_CHECKS = {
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
NPM_MANIFESTS = {
    "apps/web/package-lock.json": "apps/web/package.json",
    "packages/api-client/package-lock.json": "packages/api-client/package.json",
}


class GitHubError(RuntimeError):
    """A GitHub API request failed; never merge on incomplete information."""


def require(condition: Any, reason: str) -> None:
    if not condition:
        raise PolicyError(reason)


def sha(value: Any) -> str:
    require(isinstance(value, str) and re.fullmatch(r"[a-f0-9]{40}", value), "invalid commit SHA")
    return value


def is_dependabot(user: Any) -> bool:
    return (
        isinstance(user, dict)
        and user.get("login") == "dependabot[bot]"
        and user.get("type") == "Bot"
        and user.get("id") == BOT_ID
    )


class GitHub:
    """Use the runner's short-lived token; no shell, PR checkout, or PR execution."""

    def request(self, path: str, *, body: dict[str, Any] | None = None) -> Any:
        command = ["gh", "api", f"repos/{REPOSITORY}/{path}", "--method", "PUT" if body is not None else "GET"]
        if body is not None:
            command.extend(["--input", "-"])
        try:
            result = subprocess.run(
                command, input=json.dumps(body) if body is not None else None,
                text=True, encoding="utf-8", capture_output=True, check=True, timeout=60,
            )
            return json.loads(result.stdout)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            # API errors and responses may contain untrusted text. Do not emit them as
            # workflow commands or log credentials.
            raise GitHubError("GitHub API request failed") from exc

    def list_open(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for page in range(1, 11):
            rows = self.request(f"pulls?state=open&base=main&per_page=100&page={page}")
            if not isinstance(rows, list):
                raise GitHubError("unexpected PR list response")
            result.extend(rows)
            if len(rows) < 100:
                return result
        raise GitHubError("PR list exceeded reconciliation limit")

    def main_sha(self) -> str:
        return sha(self.request("git/ref/heads/main")["object"]["sha"])

    def manifest(self, path: str, revision: str) -> dict[str, Any]:
        # Only exact allowlisted paths can reach this function.
        response = self.request(f"contents/{path}?{urlencode({'ref': revision})}")
        require(response.get("encoding") == "base64", "manifest unavailable")
        return json.loads(base64.b64decode(response["content"]).decode("utf-8"))


def validate_pr(pr: dict[str, Any], current_base: str) -> str:
    require(is_dependabot(pr.get("user")), "not a verified Dependabot account")
    require(pr.get("state") == "open" and pr.get("draft") is False, "closed or draft")
    head, base = pr["head"], pr["base"]
    require(
        base["ref"] == "main" and base["repo"]["full_name"] == REPOSITORY
        and head["repo"]["full_name"] == REPOSITORY and head["repo"]["id"] == base["repo"]["id"],
        "different source repository or target branch",
    )
    require(head["ref"].startswith(("dependabot/uv/", "dependabot/npm_and_yarn/")), "manual ecosystem")
    require(base["sha"] == current_base, "main changed")
    require(pr.get("mergeable") is True and pr.get("mergeable_state") == "clean", "not clean and mergeable")
    require(not pr.get("requested_reviewers") and not pr.get("requested_teams"), "review requested")
    require(
        not HOLD_LABELS.intersection(label["name"].lower() for label in pr["labels"]),
        "manual hold label",
    )
    require(pr.get("commits") == 1, "expected one verified bot commit")
    return sha(head["sha"])


def validate_commit(commits: Any, head: str, base: str) -> None:
    require(isinstance(commits, list) and len(commits) == 1, "unexpected commit count")
    commit = commits[0]
    require(commit["sha"] == head and is_dependabot(commit.get("author")), "non-bot or changed commit")
    committer = commit.get("committer") or {}
    verification = commit["commit"]["verification"]
    require(
        committer.get("login") == "web-flow" and committer.get("id") == GITHUB_COMMITTER_ID
        and verification.get("verified") is True and verification.get("reason") == "valid",
        "commit is not verified by GitHub",
    )
    require([parent["sha"] for parent in commit["parents"]] == [base], "branch is not based on current main")


def validate_checks(data: Any, head: str) -> None:
    rows = data["check_runs"]
    require(data["total_count"] == len(rows) and bool(rows), "incomplete check results")
    seen: set[str] = set()
    for check in rows:
        name = check["name"]
        require(check.get("head_sha") == head, "check belongs to another commit")
        require(check.get("status") == "completed" and check.get("conclusion") == "success", "check not successful")
        if name in EXPECTED_CHECKS:
            require(name not in seen and check["app"]["slug"] == EXPECTED_CHECKS[name], "unexpected check source")
            seen.add(name)
    require(seen == set(EXPECTED_CHECKS), "missing required CI or CodeQL checks")


def validate_workflow(data: Any, workflow: str, head: str) -> None:
    runs = data["workflow_runs"]
    require(bool(runs), "missing PR workflow run")
    latest = max(runs, key=lambda run: (run["run_number"], run["run_attempt"]))
    require(
        latest["head_sha"] == head and latest["event"] == "pull_request"
        and latest["path"] == f".github/workflows/{workflow}"
        and latest["head_repository"]["full_name"] == REPOSITORY
        and latest["status"] == "completed" and latest["conclusion"] == "success",
        "latest PR workflow did not succeed",
    )


def validate_reviews(reviews: Any) -> None:
    require(isinstance(reviews, list) and len(reviews) < 100, "incomplete review history")
    latest: dict[int, str] = {}
    for review in reviews:
        if review["state"] in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
            latest[review["user"]["id"]] = review["state"]
    require("CHANGES_REQUESTED" not in latest.values(), "review changes requested")


def validate_main_rules(rules: Any) -> None:
    """Do not operate if the repository's mandatory merge gates were removed."""
    require(isinstance(rules, list), "branch rules unavailable")
    require(any(rule["type"] == "pull_request" for rule in rules), "main does not require a pull request")
    require(
        any(
            rule["type"] == "required_status_checks"
            and rule["parameters"]["strict_required_status_checks_policy"] is True
            and any(check["context"] == "CI required" for check in rule["parameters"]["required_status_checks"])
            for rule in rules
        ),
        "strict CI required protection missing",
    )
    require(
        any(
            rule["type"] == "code_scanning"
            and any(
                tool["tool"] == "CodeQL" and tool["alerts_threshold"] == "errors"
                and tool["security_alerts_threshold"] in {"high_or_higher", "medium_or_higher", "all"}
                for tool in rule["parameters"]["code_scanning_tools"]
            )
            for rule in rules
        ),
        "CodeQL branch protection missing or weakened",
    )


def check_status(api: GitHub, head: str) -> None:
    validate_checks(api.request(f"commits/{head}/check-runs?filter=latest&per_page=100"), head)
    statuses = api.request(f"commits/{head}/status?per_page=100")
    require(
        statuses["total_count"] == len(statuses["statuses"])
        and all(status["state"] == "success" for status in statuses["statuses"]),
        "commit status not successful",
    )
    for workflow in ("ci.yml", "codeql.yml"):
        query = urlencode({"head_sha": head, "event": "pull_request", "per_page": 10})
        validate_workflow(api.request(f"actions/workflows/{workflow}/runs?{query}"), workflow, head)


def evaluate(api: GitHub, number: int) -> tuple[str, str]:
    base = api.main_sha()
    pr = api.request(f"pulls/{number}")
    head = validate_pr(pr, base)
    validate_commit(api.request(f"pulls/{number}/commits?per_page=100"), head, base)
    files = api.request(f"pulls/{number}/files?per_page=100")
    require(isinstance(files, list) and len(files) == pr["changed_files"] < 100, "incomplete changed files")
    locks = validate_files(files)
    require(
        (locks == {"uv.lock"} and pr["head"]["ref"].startswith("dependabot/uv/"))
        or ("uv.lock" not in locks and pr["head"]["ref"].startswith("dependabot/npm_and_yarn/")),
        "branch ecosystem and files disagree",
    )
    filenames = {file["filename"] for file in files}
    for lock, manifest in NPM_MANIFESTS.items():
        if lock in locks and manifest in filenames:
            validate_npm_manifest(api.manifest(manifest, base), api.manifest(manifest, head))
    changes = api.request(f"dependency-graph/compare/{base}...{head}")
    validate_dependency_changes(changes, locks)
    validate_reviews(api.request(f"pulls/{number}/reviews?per_page=100"))
    check_status(api, head)
    return base, head


def reconcile(api: GitHub, *, apply: bool) -> tuple[int, int]:
    eligible = merged = 0
    validate_main_rules(api.request("rules/branches/main"))
    policy_revision = sha(os.environ.get("GITHUB_SHA")) if apply and os.environ.get("GITHUB_ACTIONS") == "true" else None
    candidates = [pr for pr in api.list_open() if is_dependabot(pr.get("user"))]
    print(f"Found {len(candidates)} verified Dependabot PR(s); human PRs excluded.")
    for candidate in sorted(candidates, key=lambda item: item["number"]):
        number = candidate["number"]
        if type(number) is not int or number <= 0:
            raise GitHubError("invalid PR number")
        try:
            base, head = evaluate(api, number)
            if policy_revision is not None:
                require(base == policy_revision, "workflow policy is not from current main")
            eligible += 1
            if not apply:
                print(f"PR #{number}: eligible (dry run, no changes).")
                continue
            # Re-read state after all slow checks; GitHub binds the actual merge
            # to this SHA and enforces the protected-branch rules atomically.
            require(api.main_sha() == base, "main changed during evaluation")
            require(validate_pr(api.request(f"pulls/{number}"), base) == head, "head changed during evaluation")
            validate_main_rules(api.request("rules/branches/main"))
            validate_reviews(api.request(f"pulls/{number}/reviews?per_page=100"))
            check_status(api, head)
            result = api.request(f"pulls/{number}/merge", body={"sha": head, "merge_method": "merge"})
            if result.get("merged") is not True:
                raise GitHubError("GitHub did not confirm the merge")
            print(f"PR #{number}: merged the verified head.")
            merged += 1
            # Other PRs need a fresh rebase and CI against the new main.
            break
        except PolicyError as exc:
            reason = " ".join(str(exc).splitlines())[:240]
            print(f"PR #{number}: held ({reason}).")
        except (KeyError, TypeError, ValueError) as exc:
            print(f"PR #{number}: held (missing or unsupported GitHub metadata: {type(exc).__name__}).")
    return eligible, merged


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="merge eligible PRs; default is read-only")
    args = parser.parse_args()
    if os.environ.get("GITHUB_ACTIONS") == "true" and (
        os.environ.get("GITHUB_REPOSITORY") != REPOSITORY or os.environ.get("GITHUB_REF") != "refs/heads/main"
    ):
        parser.error("reconciliation must run on the trusted main branch of MarkiNote")
    eligible, merged = reconcile(GitHub(), apply=args.apply)
    summary = f"Eligible: {eligible}; merged: {merged}; {'apply' if args.apply else 'dry run'}."
    print(summary)
    if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary_path, "a", encoding="utf-8") as stream:
            stream.write(f"### Dependabot reconciliation\n\n{summary}\n")


if __name__ == "__main__":
    main()
