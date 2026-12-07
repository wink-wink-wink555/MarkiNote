"""Fail-closed, side-effect-free policy for automatic dependency merges."""

from __future__ import annotations

import re


class PolicyError(ValueError):
    """This update requires manual review."""


LOCK_ECOSYSTEMS = {
    "uv.lock": "pip",
    "apps/web/package-lock.json": "npm",
    "packages/api-client/package-lock.json": "npm",
}
NPM_MANIFEST_LOCKS = {
    "apps/web/package.json": "apps/web/package-lock.json",
    "packages/api-client/package.json": "packages/api-client/package-lock.json",
}
LOW_RISK_MINOR = {
    "pip": frozenset({"certifi", "markdown", "bleach", "pygments", "beautifulsoup4", "soupsieve"}),
    "npm": frozenset({
        "dompurify", "@codemirror/commands", "@codemirror/lang-markdown", "@codemirror/language",
        "@codemirror/search", "@codemirror/state", "@codemirror/view", "@lezer/highlight",
        "@testing-library/jest-dom", "@testing-library/react", "@testing-library/user-event",
        "@types/dompurify", "@types/katex", "@types/node", "@types/react", "@types/react-dom",
    }),
}
_COMPONENT = r"(?:0|[1-9][0-9]{0,8})"
_VERSION = re.compile(rf"({_COMPONENT})\.({_COMPONENT})(?:\.({_COMPONENT}))?", re.ASCII)
_NPM_RANGE = re.compile(rf"([~^]?)({_COMPONENT}\.{_COMPONENT}\.{_COMPONENT})", re.ASCII)
_SCOPES = frozenset({"runtime", "development"})
_SEVERITIES = frozenset({"low", "moderate", "high", "critical"})
_PACKAGE_NAMES = {
    "pip": re.compile(r"[a-z0-9](?:[a-z0-9._-]*[a-z0-9])?", re.ASCII),
    "npm": re.compile(r"(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*", re.ASCII),
}


def _string_field(record: dict, field: str) -> str:
    if not isinstance(record, dict) or not isinstance(value := record.get(field), str) or not value:
        raise PolicyError(f"Missing or invalid field: {field}")
    return value


def validate_files(files: list[dict]) -> set[str]:
    """Accept modifications only to known locks and matching npm manifests."""
    if not isinstance(files, list) or not files:
        raise PolicyError("No complete changed-file list")
    paths: set[str] = set()
    for record in files:
        name = _string_field(record, "filename")
        if name in paths:
            raise PolicyError(f"Duplicate changed file: {name}")
        if name not in LOCK_ECOSYSTEMS and name not in NPM_MANIFEST_LOCKS:
            raise PolicyError(f"Path requires manual review: {name}")
        if _string_field(record, "status") != "modified" or record.get("previous_filename") is not None:
            raise PolicyError(f"Only in-place modifications are allowed: {name}")
        paths.add(name)
    locks = paths.intersection(LOCK_ECOSYSTEMS)
    if not locks or any(NPM_MANIFEST_LOCKS[name] not in locks for name in paths.intersection(NPM_MANIFEST_LOCKS)):
        raise PolicyError("A changed manifest must have a matching changed lockfile")
    return locks


def _version(value: str, ecosystem: str) -> tuple[int, int, int]:
    if not isinstance(value, str):
        raise PolicyError("Invalid dependency version")
    match = _VERSION.fullmatch(value)
    if not match or (ecosystem == "npm" and match.group(3) is None):
        raise PolicyError(f"Version requires manual review: {value!r}")
    return int(match.group(1)), int(match.group(2)), int(match.group(3) or "0")


def _validate_upgrade(name: str, ecosystem: str, old: str, new: str) -> None:
    if not _PACKAGE_NAMES[ecosystem].fullmatch(name):
        raise PolicyError(f"Unknown package name format: {name!r}")
    before = _version(old, ecosystem)
    after = _version(new, ecosystem)
    if after <= before:
        raise PolicyError(f"Not a strictly increasing version: {name}")
    if before[0] != after[0]:
        raise PolicyError(f"Major update requires manual review: {name}")
    if before[1] != after[1] and (before[0] == 0 or name not in LOW_RISK_MINOR[ecosystem]):
        raise PolicyError(f"Minor update requires manual review: {name}")


def _validate_vulnerabilities(record: dict, change_type: str) -> None:
    if "vulnerabilities" not in record:
        return
    vulnerabilities = record["vulnerabilities"]
    if not isinstance(vulnerabilities, list):
        raise PolicyError("Invalid vulnerability records")
    for vulnerability in vulnerabilities:
        severity = _string_field(vulnerability, "severity")
        if severity not in _SEVERITIES:
            raise PolicyError("Unknown vulnerability severity")
        if change_type == "added" and severity in {"high", "critical"}:
            raise PolicyError("Updated dependency contains a high or critical vulnerability")


def validate_dependency_changes(changes: list[dict], locks: set[str]) -> None:
    """Require paired, stable, low-risk upgrades for every changed lock."""
    if not isinstance(locks, set) or not locks or not locks.issubset(LOCK_ECOSYSTEMS):
        raise PolicyError("Missing or unknown changed lockfiles")
    if not isinstance(changes, list) or not changes:
        raise PolicyError("Missing dependency graph changes")
    pairs: dict[tuple[str, str, str, str], dict[str, str]] = {}
    seen_locks: set[str] = set()
    for record in changes:
        manifest = _string_field(record, "manifest")
        ecosystem = _string_field(record, "ecosystem")
        scope = _string_field(record, "scope")
        name = _string_field(record, "name")
        version = _string_field(record, "version")
        change_type = _string_field(record, "change_type")
        if manifest not in locks or ecosystem != LOCK_ECOSYSTEMS[manifest] or scope not in _SCOPES:
            raise PolicyError("Unknown or inconsistent dependency graph entry")
        if change_type not in {"removed", "added"}:
            raise PolicyError(f"Unknown dependency change: {change_type}")
        _validate_vulnerabilities(record, change_type)
        # Treat graph name and scope exactly; ambiguous duplicate resolutions and
        # scope changes are deliberately left for human review.
        key = ecosystem, manifest, name, scope
        versions = pairs.setdefault(key, {})
        if change_type in versions:
            raise PolicyError(f"Ambiguous dependency versions: {name}")
        versions[change_type] = version
        seen_locks.add(manifest)
    if seen_locks != locks:
        raise PolicyError("Dependency graph does not cover all changed lockfiles")
    for (ecosystem, _, name, _), versions in pairs.items():
        if set(versions) != {"removed", "added"}:
            raise PolicyError(f"Dependency addition or removal requires manual review: {name}")
        _validate_upgrade(name, ecosystem, versions["removed"], versions["added"])


def validate_npm_manifest(before: dict, after: dict) -> None:
    """Require existing dependencies' version ranges to be the only edits."""
    if not isinstance(before, dict) or not isinstance(after, dict) or before.keys() != after.keys():
        raise PolicyError("Npm manifest shape changed")
    changed = False
    for key in before:
        old, new = before[key], after[key]
        if old == new:
            continue
        if key not in {"dependencies", "devDependencies"}:
            raise PolicyError(f"Npm field requires manual review: {key}")
        if not isinstance(old, dict) or not isinstance(new, dict) or old.keys() != new.keys():
            raise PolicyError(f"Npm dependency names changed: {key}")
        for name in old:
            if old[name] == new[name]:
                continue
            if not isinstance(name, str) or not name or not isinstance(old[name], str) or not isinstance(new[name], str):
                raise PolicyError("Invalid npm dependency entry")
            previous = _NPM_RANGE.fullmatch(old[name])
            current = _NPM_RANGE.fullmatch(new[name])
            if not previous or not current or previous.group(1) != current.group(1):
                raise PolicyError(f"Npm version range requires manual review: {name}")
            _validate_upgrade(name, "npm", previous.group(2), current.group(2))
            changed = True
    if not changed:
        raise PolicyError("No npm dependency range changes")
