"""HTTP entity-tag conditions, separate from the document content revision."""

from __future__ import annotations

import re

from .errors import DocumentValidationError

_TAG = re.compile(r'(?:W/)?"[\x21\x23-\x7e\x80-\xff]*"')


def normalize_content_version(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    if len(normalized) >= 2 and normalized[0] == normalized[-1] == '"':
        return normalized[1:-1]
    return normalized


def parse_entity_tags(value: str) -> tuple[str, ...]:
    value = value.strip(" \t")
    if value == "*":
        return ("*",)
    tags: list[str] = []
    offset = 0
    while offset < len(value):
        if value[offset] in ", \t":
            offset += 1
            continue
        match = _TAG.match(value, offset)
        if match is None:
            raise DocumentValidationError("Invalid entity-tag condition")
        tags.append(match.group())
        offset = match.end()
        while offset < len(value) and value[offset] in " \t":
            offset += 1
        if offset < len(value) and value[offset] != ",":
            raise DocumentValidationError("Invalid entity-tag condition")
    if not tags:
        raise DocumentValidationError("Empty entity-tag condition")
    return tuple(tags)


def matches_entity_tag(tags: tuple[str, ...], current: str, *, weak: bool = False) -> bool:
    if tags == ("*",):
        return True
    if weak:
        return current.removeprefix("W/") in {tag.removeprefix("W/") for tag in tags}
    return not current.startswith("W/") and current in tags
