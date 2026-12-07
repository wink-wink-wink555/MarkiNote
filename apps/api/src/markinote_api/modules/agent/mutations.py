"""Bind write decisions to the concrete filesystem resources the user reviewed."""
from __future__ import annotations

import difflib
import os
from pathlib import Path
from typing import Any

from markinote_api.modules.agent.tools import DOCUMENT_EXTENSIONS, MAX_TOOL_FILE_BYTES
from markinote_api.modules.documents.service import DocumentService
from markinote_api.platform.files import safe_filename
from markinote_api.platform.paths import normalize_relative_path, resolve_under_root


class MutationBlocked(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def resource_key(path: str) -> str:
    return path.replace("\\", "/")


def _resolve(root: Path, value: str, *, allow_root: bool = False) -> tuple[Path, str]:
    path, relative = resolve_under_root(root, value, allow_root=allow_root)
    for component in relative.split("/") if relative else ():
        safe_filename(component)
    return path, relative


def _directory_identity(path: Path) -> list[int]:
    if not path.is_dir():
        raise MutationBlocked("document_not_found", "目标父目录不存在。")
    info = path.stat()
    return [info.st_dev, info.st_ino]


def mutation_paths(root: Path, tool: str, arguments: dict[str, Any]) -> tuple[str | None, str | None]:
    """Resolve concrete source/destination once, including a directory move target."""
    if tool in {"write_file", "edit_file", "create_file"}:
        path_value = arguments.get("path")
        if not isinstance(path_value, str) or Path(path_value).suffix.lstrip(".").casefold() not in DOCUMENT_EXTENSIONS:
            raise MutationBlocked("invalid_document_request", "只允许修改支持的文档类型。")
        content = arguments.get("content", "" if tool == "create_file" else None)
        if tool != "edit_file" and (not isinstance(content, str) or len(content.encode("utf-8")) > MAX_TOOL_FILE_BYTES):
            raise MutationBlocked("invalid_document_request", "文档内容无效或超过大小限制。")
    if tool in {"create_file", "create_folder"}:
        path, destination = _resolve(root, arguments["path"])
        _directory_identity(path.parent)
        if path.exists():
            raise MutationBlocked("document_already_exists", "目标路径已存在。")
        return None, destination
    source_field = "source" if tool == "move_item" else "path"
    path, source = _resolve(root, arguments[source_field])
    if not path.exists():
        raise MutationBlocked("document_not_found", "目标文件或目录不存在。")
    if tool != "move_item":
        return source, None
    target_argument = arguments["target"]
    target, _ = _resolve(root, "" if target_argument in {"", "/", "\\"} else target_argument, allow_root=True)
    if target.is_dir():
        target = target / path.name
    target, destination = _resolve(root, target.relative_to(root.resolve()).as_posix())
    _directory_identity(target.parent)
    if target.exists() or (path.is_dir() and target.is_relative_to(path)):
        raise MutationBlocked("invalid_destination", "目标已存在，或者位于待移动目录内部。")
    return source, destination


def scope_requires_approval(
    root: Path,
    tool: str,
    source: str | None,
    destination: str | None,
    writable_files: list[str],
    writable_directories: list[str],
) -> bool:
    def same_resource(left: Path, right: Path) -> bool:
        try:
            return os.path.normcase(str(left)) == os.path.normcase(str(right)) and os.path.samefile(left, right)
        except OSError:
            return False

    directories = [root / normalize_relative_path(path) for path in writable_directories]

    def in_directory(path: str) -> bool:
        resolved = root / path
        # Compare actual ancestor identity, including per-directory case
        # semantics on the filesystem. The writable root must be explicit.
        return any(same_resource(parent, directory) for parent in resolved.parents for directory in directories)

    if source and not any(same_resource(root / source, root / selected) for selected in writable_files if selected) and not in_directory(source):
        return True
    if destination and not in_directory(destination):
        return True
    return bool(tool in {"delete_item", "move_item"} and source and (root / source).is_dir())


def capture_mutation(
    documents: DocumentService,
    root: Path,
    tool: str,
    arguments: dict[str, Any],
    *,
    observed_versions: dict[str, str],
    observed_states: dict[str, str],
    require_observed: bool,
) -> dict[str, Any]:
    """Capture the exact preconditions and preview under the library lock."""
    source, destination = mutation_paths(root, tool, arguments)
    plan: dict[str, Any] = {
        "source": source,
        "destination": destination,
        "source_state": documents.resource_state(source) if source else None,
        "destination_parent": _directory_identity((root / destination).parent) if destination else None,
    }
    if source and (root / source).is_file():
        current = documents.read(source)
        version = current["version"]
        observed = observed_versions.get(resource_key(source))
        observed_state = observed_states.get(resource_key(source))
        if observed is None:
            for candidate, candidate_version in observed_versions.items():
                try:
                    if os.path.normcase(source) == os.path.normcase(candidate) and os.path.samefile(root / source, root / candidate):
                        observed = candidate_version
                        observed_state = observed_states.get(candidate)
                        break
                except OSError:
                    continue
        if (observed and observed != version) or (observed_state and observed_state != plan["source_state"]):
            raise MutationBlocked("document_version_conflict", "文件在读取后发生变化，请重新查看最新内容。")
        if require_observed and not observed:
            raise MutationBlocked("mutation_baseline_required", "请先读取该文件，再根据其内容提出修改。")
        plan["version"] = version
        if tool in {"write_file", "edit_file"}:
            before = current["content"]
            if tool == "edit_file":
                old = arguments.get("old_text")
                new = arguments.get("new_text")
                if not isinstance(old, str) or not old or not isinstance(new, str) or before.count(old) != 1:
                    raise MutationBlocked("edit_match_invalid", "原文必须有且只有一处匹配，请提供准确片段。")
                after = before.replace(old, new, 1)
            else:
                after = arguments.get("content")
                if not isinstance(after, str):
                    raise MutationBlocked("invalid_document_request", "content 必须为字符串。")
            preview = _review_diff(before, after, source, source)
            plan["full_preview"] = preview
            plan["unchanged"] = before == after
    if tool == "create_file":
        plan["full_preview"] = _review_diff("", arguments.get("content", ""), "/dev/null", destination or "") or "∅ (0 bytes)"
    if "full_preview" not in plan:
        plan["full_preview"] = " → ".join(part for part in (source, destination) if part)
        if source and (root / source).is_dir():
            plan["full_preview"] += "/" + "\n" + str(sum(1 for _ in (root / source).rglob("*"))) + " entries"
    encoded = plan["full_preview"].encode("utf-8")
    plan["preview"] = encoded[:1160].decode("utf-8", errors="ignore")
    if len(encoded) > 1160:
        plan["preview"] += "\n[…]"
    return plan


def _review_diff(before: str, after: str, source: str, destination: str) -> str:
    diff = difflib.unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True),
                                fromfile=source, tofile=destination, lineterm="\n")
    return "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in diff)


def verify_mutation(documents: DocumentService, root: Path, plan: dict[str, Any]) -> None:
    """Recheck the reviewed state while holding the same lock as the write."""
    source, destination = plan.get("source"), plan.get("destination")
    if source and documents.resource_state(source) != plan.get("source_state"):
        raise MutationBlocked("document_version_conflict", "源文件或目录在确认前发生变化，请重新审阅。")
    if destination:
        path, _ = _resolve(root, destination)
        if path.exists() or _directory_identity(path.parent) != plan.get("destination_parent"):
            raise MutationBlocked("document_version_conflict", "目标位置在确认前发生变化，请重新审阅。")
