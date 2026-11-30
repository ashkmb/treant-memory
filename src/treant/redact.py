"""Pure replacement helpers for the owner `redact` command."""

import json
from typing import Any

REPLACEMENT = "[removed]"
MIN_LEN = 8


def json_needle(needle: str) -> str:
    """The needle as it appears inside a JSON string literal."""
    return json.dumps(needle, ensure_ascii=False)[1:-1]


def replace_text(text: str, needle: str) -> tuple[str, int]:
    count = text.count(needle)
    if not count:
        return text, 0
    return text.replace(needle, REPLACEMENT), count


def replace_json(value: Any, needle: str) -> tuple[Any, int]:
    """Replace in string values at any depth; keys are untouched."""
    if isinstance(value, str):
        return replace_text(value, needle)
    if isinstance(value, list):
        out, total, changed = [], 0, False
        for item in value:
            new, n = replace_json(item, needle)
            out.append(new)
            total += n
            changed = changed or n > 0
        return (out, total) if changed else (value, 0)
    if isinstance(value, dict):
        out, total, changed = {}, 0, False
        for key, item in value.items():
            new, n = replace_json(item, needle)
            out[key] = new
            total += n
            changed = changed or n > 0
        return (out, total) if changed else (value, 0)
    return value, 0


def replace_array(items: list[str], needle: str) -> tuple[list[str], int]:
    out, total = [], 0
    for item in items:
        new, n = replace_text(item, needle)
        out.append(new)
        total += n
    return (out, total) if total else (items, 0)
