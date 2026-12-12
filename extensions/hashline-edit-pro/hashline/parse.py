"""Port of src/hashline/parse.ts."""

from __future__ import annotations

import re

from .alphabet import ALPH_RE, HASH_RUN
from .hash import ANCHOR_LEN
from ..constants import NEW_CONTENT_NOT_ARRAY_MSG
from ..line_endings import split_with_endings

_HASH_EXTRACT_RE = re.compile(HASH_RUN)
_JSON_ENVELOPE_RE = re.compile(r'^\s*\["(.*)"\]\.\s*$')


def _diag_ref(ref: str) -> str:
    trimmed = ref.strip()
    if not trimmed:
        return (
            "[E_BAD_REF] Invalid anchor. Expected a 5-character anchor (lowercase letters, "
            'e.g. "abcde") from read or grep output.'
        )
    if re.match(r"^\d+", trimmed):
        return (
            "[E_BAD_REF] Invalid anchor. Use the anchor alone (e.g. \"abcde\") with no line "
            "numbers or trailing content; anchors come from a read or grep row and are exactly "
            "5 lowercase letters."
        )
    if "│" in trimmed and "\n" in trimmed:
        lines = re.split(r"\r?\n", trimmed)
        first = lines[0] if lines else ""
        last = lines[-1] if lines else ""
        first_match = _HASH_EXTRACT_RE.search(first)
        last_match = _HASH_EXTRACT_RE.search(last)
        first_hash = first_match.group(0) if first_match else "abcde"
        last_hash = last_match.group(0) if last_match else "abcde"
        preview = first[:60]
        return (
            f"[E_BAD_REF] Invalid anchor — remove_from and remove_to must each be a single bare "
            f'5-character anchor (lowercase letters, e.g. "abcde"), not a block with HASH│content. '
            f'Received {len(lines)} lines starting "{preview}…" — use only the first hash '
            f'"{first_hash}" as remove_from and "{last_hash}" as remove_to, and put the new '
            "content (without HASH│) in text."
        )
    if "│" in trimmed:
        return (
            f'[E_BAD_REF] Invalid anchor "{trimmed[:60]}": use only the 5-character anchor, drop '
            'everything from "│" onward (any line number, gutter, and content).'
        )
    return (
        f'[E_BAD_REF] Invalid anchor "{trimmed[:60]}". Expected a 5-character anchor (lowercase '
        'letters, e.g. "abcde") from read or grep output.'
    )


def parse_hash_ref(ref: str, warnings=None, label: str = "anchor") -> dict:
    trimmed = ref.strip()
    if (
        len(trimmed) >= 2
        and (trimmed[0] == '"' or trimmed[0] == "'")
        and trimmed[-1] == trimmed[0]
    ):
        unquoted = trimmed[1:-1].strip()
    else:
        unquoted = trimmed

    if len(unquoted) == ANCHOR_LEN and ALPH_RE.match(unquoted):
        hash_value = unquoted.lower()
        if hash_value != unquoted and warnings is not None:
            warnings.append(f'[W_ANCHOR_CASE] {label} "{unquoted}" was lowercased to "{hash_value}".')
        return {"hash": hash_value}

    raise ValueError(_diag_ref(unquoted))


def _unwrap_json_envelope(line: str) -> str:
    match = _JSON_ENVELOPE_RE.match(line)
    if not match:
        return line
    without_dot = line.strip()[:-1]
    import json

    try:
        parsed = json.loads(without_dot)
    except (ValueError, TypeError):
        return match.group(1)
    if isinstance(parsed, list) and len(parsed) == 1 and isinstance(parsed[0], str):
        return parsed[0]
    return line


def parse_text_with_separators(edit):
    if not isinstance(edit, list) or any(not isinstance(line, str) for line in edit):
        raise ValueError(NEW_CONTENT_NOT_ARRAY_MSG)
    lines = []
    separators = []
    for element in edit:
        text = _unwrap_json_envelope(element)
        parsed, endings = split_with_endings(text)
        line_count = len(parsed) - 1 if text.endswith("\n") or text.endswith("\r") else len(parsed)
        for index in range(line_count):
            lines.append(parsed[index])
            separators.append(endings[index])
    return {"lines": lines, "separators": separators}


def parse_text(edit):
    return parse_text_with_separators(edit)["lines"]


def parse_payload_text(text: str):
    if len(text) == 0:
        return {"lines": [], "separators": []}
    parsed, endings = split_with_endings(text)
    line_count = len(parsed) - 1 if text.endswith("\n") or text.endswith("\r") else len(parsed)
    return {"lines": parsed[:line_count], "separators": endings[:line_count]}
