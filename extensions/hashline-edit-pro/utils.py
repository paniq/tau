"""Port of src/utils.ts."""

from __future__ import annotations

import re
from typing import Optional

from .constants import MAX_BYTES, NUL_CONTENT_MSG
from .line_endings import split_with_endings
from .hashline.alphabet import HASH_CLASS

_HASH_ROW_RE = re.compile(rf"^{HASH_CLASS}│")


def is_rec(value) -> bool:
    return isinstance(value, dict)


ANCHOR_ALIASES = {
    "remove": {"replace_from": "remove_from", "replace_to": "remove_to"},
    "replace": {"remove_from": "replace_from", "remove_to": "replace_to"},
}


def _normalize_anchor_aliases(record: dict, pair: str) -> None:
    for alias, canonical in ANCHOR_ALIASES[pair].items():
        if alias not in record:
            continue
        if record.get(canonical) is None:
            record[canonical] = record[alias]
        del record[alias]


def _normalize_edit_lines(record: dict) -> None:
    value = record.get("text")
    if isinstance(value, list) and all(isinstance(entry, str) for entry in value):
        record["text"] = _legacy_lines_to_text(value)


def normalize_request(input_value, pair: Optional[str] = None):
    if not is_rec(input_value):
        return input_value
    record = dict(input_value)
    _normalize_edit_lines(record)
    if pair is not None:
        _normalize_anchor_aliases(record, pair)
    return record


def make_prepare_arguments(pair: Optional[str] = None):
    def prepare(args):
        return normalize_request(args, pair)

    return prepare


def split_lines(text: str):
    if len(text) == 0:
        return [""]
    lines = text.split("\n")
    return lines[:-1] if text.endswith("\n") else lines


def splice_all(target: list, start: int, delete_count: int, items):
    import math

    raw_start = 0 if math.isnan(start) else int(start)
    at = max(len(target) + raw_start, 0) if raw_start < 0 else min(raw_start, len(target))
    raw_count = 0 if math.isnan(delete_count) else int(delete_count)
    remove = max(0, min(raw_count, len(target) - at))
    removed = target[at : at + remove]
    tail = target[at + remove :]
    additions = list(items) if items is target else items
    del target[at:]
    target.extend(additions)
    target.extend(tail)
    return removed


def anchor_carry_index(direction: str, line_count: int) -> int:
    return 0 if direction == "after" else line_count


def vis_lines(text: str):
    return [] if len(text) == 0 else split_lines(text)


def is_blank_line(line) -> bool:
    return not (line or "").strip()


def reject_unknown_fields(obj: dict, allowed: set, label: str, hint: Optional[str] = None) -> None:
    unknown = [key for key in obj if key not in allowed]
    if unknown:
        suffix = f" {hint}" if hint else ""
        raise ValueError(
            f"[E_BAD_SHAPE] {label} contains unknown or unsupported fields: "
            f"{', '.join(unknown)}.{suffix}"
        )


def cnt_diff(diff: str, marker: str) -> int:
    if not diff:
        return 0
    count = 0
    triple = marker * 3
    for line in diff.split("\n"):
        if line.startswith(marker) and not line.startswith(triple):
            count += 1
    return count


def abort_if(signal) -> None:
    if signal is not None and getattr(signal, "aborted", False):
        raise RuntimeError("Operation aborted")


def assert_no_nul(lines) -> None:
    if any("\0" in line for line in lines):
        raise ValueError(NUL_CONTENT_MSG)


_IO_ERROR_CODES = {
    "ENOENT": "E_NOT_FOUND",
    "EACCES": "E_ACCESS",
    "EPERM": "E_ACCESS",
    "EROFS": "E_ACCESS",
    "EISDIR": "E_ACCESS",
    "ENOTDIR": "E_ACCESS",
    "EEXIST": "E_ACCESS",
    "ELOOP": "E_ACCESS",
    "ENOSPC": "E_ACCESS",
    "EDQUOT": "E_ACCESS",
    "EMFILE": "E_ACCESS",
    "ENFILE": "E_ACCESS",
    "ENAMETOOLONG": "E_ACCESS",
}




def io_error_code(error) -> Optional[str]:
    import errno as _errno

    code = getattr(error, "errno", None)
    if code is None:
        return None
    try:
        name = _errno.errorcode.get(code)
    except (KeyError, TypeError, OSError):
        name = None
    return _IO_ERROR_CODES.get(name) if name else None


_HARNESS_CODE_RE = re.compile(r"\[[EWH]_[A-Z0-9_]+\]")


def map_io_error(error, action: str, path: str):
    message = str(error)
    if _HARNESS_CODE_RE.search(message):
        return error
    mapped = io_error_code(error)
    if mapped is None:
        return error if isinstance(error, Exception) else ValueError(message)
    return ValueError(f"[{mapped}] Cannot {action} {path}: {message}")


def truncate_to_bytes(s: str, max_bytes: int) -> str:
    encoded = s.encode("utf-8")
    if len(encoded) <= max_bytes:
        return s
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def get_cached(cache: dict, key, compute):
    if key in cache:
        return cache[key]
    value = compute(key)
    cache[key] = value
    return value


def is_hash_row(line: str) -> bool:
    return _HASH_ROW_RE.match(line) is not None


def gutter_width(max_value: int, fallback: int) -> int:
    return len(str(max_value or fallback))


def _format_gutter(n: int, width: int) -> str:
    return str(n).rjust(width) + " │ "


def _blank_gutter(width: int) -> str:
    return " " * width + " │ "

def with_line_numbers(text: str, numbers) -> str:
    """Prefix each line with its line-number gutter; entries that are None stay blank."""
    lines = text.split("\n")
    numbers = list(numbers or [])
    maximum = max((n for n in numbers if n is not None), default=0)
    width = gutter_width(maximum, len(lines))
    out = []
    for index, line in enumerate(lines):
        number = numbers[index] if index < len(numbers) else None
        out.append((_format_gutter(number, width) if number is not None else _blank_gutter(width)) + line)
    return "\n".join(out)
def numbered_read(text: str, offset: int) -> str:
    lines = text.split("\n")
    hash_lines = sum(1 for line in lines if is_hash_row(line))
    max_value = offset + hash_lines - 1 if hash_lines > 0 else offset
    width = gutter_width(max_value, offset)
    n = offset
    out = []
    for line in lines:
        if not is_hash_row(line):
            out.append(line)
        else:
            out.append(_format_gutter(n, width) + line)
            n += 1
    return "\n".join(out)


def with_line_numbers(text: str, numbers) -> str:
    lines = text.split("\n")
    nums = numbers or []
    max_value = 0
    for n in nums:
        if n is not None and n > max_value:
            max_value = n
    width = gutter_width(max_value, len(lines))
    out = []
    for i, line in enumerate(lines):
        n = nums[i] if i < len(nums) else None
        prefix = _format_gutter(n, width) if n is not None else _blank_gutter(width)
        out.append(prefix + line)
    return "\n".join(out)


def clip_line(line: str, max_len: int = 200) -> str:
    flat = line.replace("\n", "\\n")
    return f"{flat[:max_len]}..." if len(flat) > max_len else flat


def _format_line_limit(display_path: str, limit: int, count) -> str:
    detail = f"has more than {limit}" if count is None else f"has {count}"
    return (
        f"[E_FILE_TOO_LARGE] {display_path} {detail} lines, exceeding the {limit}-line "
        "hashline limit. For very large files, use write."
    )


def assert_line_count(count: int, display_path: str, limit: int) -> None:
    if count > limit:
        raise ValueError(_format_line_limit(display_path, limit, count))


def assert_line_limit(content: str, display_path: str, limit: int) -> None:
    assert_line_count(len(split_lines(content)), display_path, limit)


def assert_byte_limit(content: str, display_path: str, limit: int = MAX_BYTES) -> None:
    if len(content.encode("utf-8")) > limit:
        raise ValueError(
            f"[E_FILE_TOO_LARGE] File is too large: {display_path} (exceeds the "
            f"{limit // (1024 * 1024)}MB size limit). For very large files, use write."
        )


def line_limit_more_than_message(display_path: str, limit: int) -> str:
    return _format_line_limit(display_path, limit, None)


# -- string-array decoding (tolerant parsing of "text" arguments) ----------------

_FENCE_RE = re.compile(r"^```[^\n]*\n([\s\S]*?)\n?```$")
_JSON_ENVELOPE_RE = re.compile(r'^\s*\["(.*)"\]\.\s*$')


def _strip_code_fence(text: str) -> str:
    trimmed = text.strip()
    fenced = _FENCE_RE.match(trimmed)
    return fenced.group(1).strip() if fenced else trimmed


def _array_literal_end(text: str) -> int:
    depth = 0
    quote = None
    escaped = False
    for index, char in enumerate(text):
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if quote is not None:
            if char == quote:
                quote = None
            continue
        if char in ("\"", "'"):
            quote = char
            continue
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                return index + 1
    return -1


def _strip_trailing_member_call(text: str) -> str:
    if not text.startswith("["):
        return text
    end = _array_literal_end(text)
    if end < 0:
        return text
    rest = text[end:]
    if not rest.strip():
        return text
    if not rest.strip().startswith(".") or not rest.strip().endswith(")"):
        return text
    return text[:end]


def _json_string_array(text: str):
    import json

    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        return None
    if isinstance(parsed, list) and all(isinstance(entry, str) for entry in parsed):
        return parsed
    return None


def _decode_escape(char: str):
    return {
        '"': '"',
        "'": "'",
        "\\": "\\",
        "/": "/",
        "b": "\b",
        "f": "\f",
        "n": "\n",
        "r": "\r",
        "t": "\t",
    }.get(char)


def _scan_quoted_segment(inner: str, start: int):
    quote = inner[start]
    out = []
    index = start + 1
    while index < len(inner):
        char = inner[index]
        if char == "\\":
            escaped = inner[index + 1] if index + 1 < len(inner) else None
            if escaped is None:
                return None
            if escaped == "u":
                hex_digits = inner[index + 2 : index + 6]
                if not re.fullmatch(r"[0-9a-fA-F]{4}", hex_digits):
                    return None
                out.append(chr(int(hex_digits, 16)))
                index += 6
                continue
            decoded = _decode_escape(escaped)
            if decoded is None:
                return None
            out.append(decoded)
            index += 2
            continue
        if char == quote:
            return "".join(out), index + 1
        out.append(char)
        index += 1
    return None


def _scan_array_text(inner: str):
    values = []
    index = 0
    while index < len(inner) and inner[index].isspace():
        index += 1
    if index >= len(inner):
        return []
    while True:
        if inner[index] not in ("\"", "'"):
            return None
        segment = _scan_quoted_segment(inner, index)
        if segment is None:
            return None
        value, index = segment
        values.append(value)
        while index < len(inner) and inner[index].isspace():
            index += 1
        if index >= len(inner):
            return values
        if inner[index] != ",":
            return None
        index += 1
        while index < len(inner) and inner[index].isspace():
            index += 1
        if index >= len(inner):
            return values


def _decode_array_text(value):
    if not isinstance(value, str):
        return None
    trimmed = _strip_trailing_member_call(_strip_code_fence(value))
    if not trimmed.startswith("[") or not trimmed.endswith("]"):
        return None
    decoded = _json_string_array(trimmed)
    if decoded is not None and len(decoded) > 0:
        return decoded
    scanned = _scan_array_text(trimmed[1:-1])
    return scanned if scanned is not None and len(scanned) > 0 else None


def _looks_like_string_array(value) -> bool:
    if not isinstance(value, str):
        return False
    trimmed = _strip_trailing_member_call(_strip_code_fence(value))
    return bool(re.match(r"^\[\s*['\"]", trimmed)) and not trimmed.endswith("].")


def decode_string_array(value, warnings=None, label: str = "text"):
    if isinstance(value, str):
        candidate = value
    elif isinstance(value, list) and len(value) == 1 and isinstance(value[0], str):
        candidate = value[0]
    else:
        candidate = None
    if candidate is None:
        return None
    decoded = _decode_array_text(candidate)
    if decoded is not None:
        return decoded
    if _looks_like_string_array(candidate):
        if warnings is not None:
            warnings.append(
                f"[W_BAD_SHAPE] {label} looked like a JSON array but could not be parsed; "
                f"kept as one literal line: {clip_line(candidate, 60)}"
            )
    return None


def _legacy_lines_to_text(lines) -> str:
    decoded = decode_string_array(lines) or lines
    parsed_lines = []
    parsed_separators = []
    for element in decoded:
        parsed, endings = split_with_endings(element)
        line_count = len(parsed) - 1 if element.endswith("\n") or element.endswith("\r") else len(parsed)
        for index in range(line_count):
            parsed_lines.append(parsed[index])
            parsed_separators.append(endings[index])
    out = []
    for index, line in enumerate(parsed_lines):
        separator = parsed_separators[index]
        out.append(line)
        if separator is not None:
            out.append(separator)
        elif index < len(parsed_lines) - 1:
            out.append("\n")
        elif line == "":
            out.append("\n")
    return "".join(out)


# -- literal-escape hints ---------------------------------------------------------

_LITERAL_ESCAPE_RE = re.compile(r'\\(?:u([0-9a-fA-F]{4})|([ntr"]))')
_REAL_LINE_BREAK_RE = re.compile(r"[\n\r]")
_MAX_LITERAL_ESCAPE_HINTS = 3


def _is_surrogate_escape_pair(line: str, index: int, hex_digits: str) -> bool:
    code = int(hex_digits, 16)
    if 0xD800 <= code <= 0xDBFF:
        match = re.match(r"\\u([0-9a-fA-F]{4})", line[index + 6 :])
        if match is None:
            return False
        next_code = int(match.group(1), 16)
        return 0xDC00 <= next_code <= 0xDFFF
    if 0xDC00 <= code <= 0xDFFF:
        match = re.search(r"\\u([0-9a-fA-F]{4})$", line[:index])
        if match is None:
            return False
        previous_code = int(match.group(1), 16)
        return 0xD800 <= previous_code <= 0xDBFF
    return False


def literal_escape_hints(lines, label: str):
    hints = []
    seen = set()
    for line in lines:
        if "\\" not in line:
            continue
        has_real_break = _REAL_LINE_BREAK_RE.search(line) is not None
        for match in _LITERAL_ESCAPE_RE.finditer(line):
            hex_digits = match.group(1)
            simple = match.group(2)
            if simple is not None and has_real_break:
                continue
            if hex_digits is not None:
                if hex_digits.lower() == "dddd":
                    continue
                if _is_surrogate_escape_pair(line, match.start(), hex_digits):
                    continue
            text = match.group(0)
            if text in seen:
                continue
            seen.add(text)
            hints.append(f'[H_LITERAL_ESCAPE] {label}: "{text}" written as literal text')
            if len(hints) >= _MAX_LITERAL_ESCAPE_HINTS:
                return hints
    return hints
