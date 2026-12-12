"""Port of src/hashline/resolve.ts — anchor resolution and edit validation.

Edit shapes are plain dicts:
- ``HEdit``  = {content_lines: [str], hash_bounds: (Anchor, Anchor), content_separators?: [...]}
- ``RHEdit`` = same but hash_bounds are RAnchor {line, hash}
- ``Anchor`` = {"hash": str}
"""

from __future__ import annotations

import re
from typing import Optional

from ..utils import (
    abort_if,
    assert_no_nul,
    clip_line,
    decode_string_array,
    is_blank_line,
    reject_unknown_fields,
)
from .parse import parse_hash_ref, parse_payload_text, parse_text_with_separators
from .hash import HASH_SEP, strip_row_prefix, line_checksum
from .alphabet import HASH_RUN
from ..constants import (
    MAX_RANGE_STALE_LINES,
    NEW_CONTENT_NOT_ARRAY_MSG,
    NEW_CONTENT_NOT_STRING_MSG,
)

ITEM_KS = {"text", "remove_from", "remove_to"}

ANCHOR_ROW_RE = re.compile(rf"^([+-]?)({HASH_RUN})│")
NUMBERED_ANCHOR_ROW_RE = re.compile(rf"^\s*\d+\s*[:-]?\s*│\s*({HASH_RUN})│")
PAREN_LINE_SUFFIX_RE = re.compile(
    rf"^({HASH_RUN})\s*\(\s*(?:line|lines)\s+\d+(?:\s*[-–—]\s*\d+)?\s*\)$", re.IGNORECASE
)
_UNICODE_ESC_RE = re.compile(r"\\uDDDD", re.IGNORECASE)


def _assert_aligned(file_lines, file_hashes, ctx: str) -> None:
    if len(file_hashes) != len(file_lines):
        raise ValueError(
            f"{ctx}: fileHashes.length ({len(file_hashes)}) must match "
            f"fileLines.length ({len(file_lines)})."
        )


def fmt_row(hash_value: str, line: str) -> str:
    return f"{hash_value}{HASH_SEP}{line}"


def fmt_region(hashes, lines) -> str:
    if len(hashes) != len(lines):
        raise ValueError(
            f"fmtRegion: hashes.length ({len(hashes)}) must match lines.length ({len(lines)})."
        )
    return "\n".join(fmt_row(hashes[i], lines[i]) for i in range(len(lines)))


def _res_anchor_from_map(ref: dict, hash_index: dict):
    hash_matches = hash_index.get(ref["hash"])
    if not hash_matches:
        return {"ref": ref, "kind": "not_found"}
    return {"line": hash_matches[0], "hash": ref["hash"]}


def _find_last(items, pred):
    for item in reversed(items):
        if pred(item):
            return item
    return None


def fmt_mismatch_with_hashes(mismatches, file_lines, file_hashes, file_path=None):
    _assert_aligned(file_lines, file_hashes, "fmtMismatch")
    out = []
    hashes = []
    served_map = {}
    seen = set()
    not_found = []
    for mismatch in mismatches:
        if mismatch["ref"]["hash"] in seen:
            continue
        seen.add(mismatch["ref"]["hash"])
        not_found.append(mismatch)
    if not_found:
        ref_list = ", ".join(f'"{m["ref"]["hash"]}"' for m in not_found)
        plural = "s" if len(not_found) > 1 else ""
        where = f" in {file_path}" if file_path else ""
        read_hint = f" on {file_path}" if file_path else ""
        out.append(
            f"[E_STALE_ANCHOR] {len(not_found)} stale anchor{plural}{where}: {ref_list}. "
            f"The file changed since read. Call read(){read_hint} for fresh anchors."
        )
        for m in not_found:
            ctx = m.get("context")
            if not ctx:
                continue
            frm = max(1, ctx["line"] - 1)
            to = min(len(file_lines), ctx["line"] + 1)
            rows = []
            for ln in range(frm, to + 1):
                h = file_hashes[ln - 1]
                c = file_lines[ln - 1] if ln - 1 < len(file_lines) else ""
                shown = clip_line(c)
                if shown == c:
                    hashes.append(h)
                    served_map[h] = line_checksum(c)
                rows.append(f"    {ln}: {h}│{shown}")
            out.append("")
            out.append(
                f'  Current context around resolved anchor "{ctx["hash"]}" (line {ctx["line"]}):\n'
                + "\n".join(rows)
            )
    return {"text": "\n".join(out), "hashes": hashes, "served_map": served_map}


def _assert_bounds(edit: dict) -> None:
    if "remove_from" in edit and not isinstance(edit["remove_from"], str):
        raise ValueError('[E_BAD_SHAPE] Field "remove_from" must be an anchor string (5-char anchor).')
    if "remove_to" in edit and not isinstance(edit["remove_to"], str):
        raise ValueError('[E_BAD_SHAPE] Field "remove_to" must be an anchor string (5-char anchor).')
    if not isinstance(edit.get("remove_from"), str) or not isinstance(edit.get("remove_to"), str):
        raise ValueError(
            '[E_BAD_SHAPE] The edit requires "remove_from" and "remove_to" anchor strings '
            "(5-char anchors from read output)."
        )


def _assert_item(edit: dict) -> None:
    reject_unknown_fields(edit, ITEM_KS, "Edit", "The edit takes only { text, remove_from, remove_to }.")
    _assert_bounds(edit)
    if "text" not in edit:
        raise ValueError('[E_BAD_SHAPE] The edit requires a "text" array (use [] to delete).')
    if not isinstance(edit["text"], list) or any(not isinstance(x, str) for x in edit["text"]):
        raise ValueError(NEW_CONTENT_NOT_ARRAY_MSG)


def _assert_payload_item(edit: dict) -> None:
    reject_unknown_fields(edit, ITEM_KS, "Edit", "The edit takes only { text, remove_from, remove_to }.")
    _assert_bounds(edit)
    if "text" not in edit:
        raise ValueError('[E_BAD_SHAPE] The edit requires a "text" string (use "" to delete).')
    if not isinstance(edit["text"], str):
        raise ValueError(NEW_CONTENT_NOT_STRING_MSG)


def _resolve_parsed_edit(remove_from: str, remove_to: str, parsed: dict, warnings=None) -> dict:
    replace_lines = parsed["lines"]
    assert_no_nul(replace_lines)
    bounds = [
        strip_anchor_row(ref.strip(), "remove_from/remove_to entry", warnings)
        for ref in (remove_from, remove_to)
    ]
    edit = {
        "content_lines": replace_lines,
        "hash_bounds": (
            parse_hash_ref(bounds[0], warnings, "remove_from"),
            parse_hash_ref(bounds[1], warnings, "remove_to"),
        ),
    }
    if any(sep is not None for sep in parsed["separators"]):
        edit["content_separators"] = parsed["separators"]
    return edit


def strip_anchor_row(trimmed: str, entry_label: str, warnings=None) -> str:
    numbered = NUMBERED_ANCHOR_ROW_RE.match(trimmed)
    if numbered:
        if warnings is not None:
            warnings.append(
                f'[W_BAD_REF] Stripped line-numbered row from {entry_label} "{clip_line(trimmed, 48)}".'
            )
        return numbered.group(1)
    paren = PAREN_LINE_SUFFIX_RE.match(trimmed)
    if paren:
        if warnings is not None:
            warnings.append(
                f'[W_BAD_REF] Stripped "(line N)" suffix from {entry_label} "{clip_line(trimmed, 48)}".'
            )
        return paren.group(1)
    match = ANCHOR_ROW_RE.match(trimmed)
    if not match:
        return trimmed
    marker = (
        "diff-preview marker"
        if match.group(1) == "+"
        else 'leading "-" marker'
        if match.group(1) == "-"
        else '"anchor│" prefix'
    )
    if warnings is not None:
        warnings.append(
            f'[W_BAD_REF] Stripped {marker} from {entry_label} "{clip_line(trimmed, 48)}".'
        )
    return match.group(2)


def res_edit(edit: dict, warnings=None) -> dict:
    if isinstance(edit.get("text"), str):
        _assert_payload_item(edit)
        return _resolve_parsed_edit(edit["remove_from"], edit["remove_to"], parse_payload_text(edit["text"]), warnings)
    _assert_item(edit)
    parsed = parse_text_with_separators(decode_string_array(edit["text"], warnings) or edit["text"])
    return _resolve_parsed_edit(edit["remove_from"], edit["remove_to"], parsed, warnings)


def warn_unicode_esc(edit: dict, warnings) -> None:
    if any(_UNICODE_ESC_RE.search(line) for line in edit["content_lines"]):
        warnings.append("Detected literal \\uDDDD in edit content; no autocorrection applied.")


DEFAULT_STRIP_WARNING_LOCATION = {"label": "text", "indexOffset": 0}


def _strip_row_prefixes(edit: dict, warnings, kinds, code: str, marker: str, location: dict) -> dict:
    stripped = []
    content_lines = []
    for line_index, line in enumerate(edit["content_lines"]):
        result = strip_row_prefix(line)
        if result.kind is None or result.kind not in kinds:
            content_lines.append(line)
        else:
            stripped.append(line_index)
            content_lines.append(result.text)
    if not stripped:
        return edit
    locations = ", ".join(
        f"{location['label']} line {i + 1 + location['indexOffset']}" for i in stripped
    )
    warnings.append(f"{code} Stripped {marker} from {locations}.")
    new_edit = dict(edit)
    new_edit["content_lines"] = content_lines
    return new_edit


def strip_bare_prefixes(edit: dict, warnings, location=None) -> dict:
    return _strip_row_prefixes(
        edit, warnings, ["bare"], "[W_BARE_HASH_PREFIX]", '"anchor│" prefix',
        location or DEFAULT_STRIP_WARNING_LOCATION,
    )


def strip_diff_prefixes(edit: dict, warnings, location=None) -> dict:
    return _strip_row_prefixes(
        edit, warnings, ["plus", "minus"], "[W_INVALID_PATCH]", "diff-preview marker",
        location or DEFAULT_STRIP_WARNING_LOCATION,
    )


def swap_reversed_ranges(edit: dict, file_hashes, warnings=None) -> dict:
    line_by_hash = {}
    for i, h in enumerate(file_hashes):
        line_by_hash.setdefault(h, i + 1)
    start_ref, end_ref = edit["hash_bounds"]
    start_line = line_by_hash.get(start_ref["hash"])
    end_line = line_by_hash.get(end_ref["hash"])
    if start_line is None or end_line is None or start_line <= end_line:
        return edit
    if warnings is not None:
        warnings.append(
            f'[H_RANGE_REVERSED] "remove_from" refers to line {start_line} after "remove_to" '
            f"(line {end_line}); lines {end_line}-{start_line} were replaced in document order."
        )
    new_edit = dict(edit)
    new_edit["hash_bounds"] = (end_ref, start_ref)
    return new_edit


def preserve_deletion_separators(edit: dict, file_lines, file_hashes) -> dict:
    if len(edit["content_lines"]) > 0:
        return edit
    line_by_hash = {}
    for index, hash_value in enumerate(file_hashes):
        line_by_hash.setdefault(hash_value, index)
    from_line = line_by_hash.get(edit["hash_bounds"][0]["hash"])
    to_line = line_by_hash.get(edit["hash_bounds"][1]["hash"])
    if from_line is None or to_line is None:
        return edit
    range_start = min(from_line, to_line)
    range_end = max(from_line, to_line)
    start = range_start
    end = range_end
    while start <= end and is_blank_line(file_lines[start]):
        start += 1
    while end >= start and is_blank_line(file_lines[end]):
        end -= 1
    if start > end or (start == range_start and end == range_end):
        return edit
    return {
        "content_lines": edit["content_lines"],
        "hash_bounds": ({"hash": file_hashes[start]}, {"hash": file_hashes[end]}),
        **({"content_separators": edit["content_separators"]} if "content_separators" in edit else {}),
    }


def val_edit(edit: dict, file_lines, file_hashes, warnings, signal):
    _assert_aligned(file_lines, file_hashes, "valEdit")
    mismatches = []

    hash_index = {}
    for i, h in enumerate(file_hashes):
        hash_index.setdefault(h, []).append(i + 1)

    def try_resolve(ref):
        result = _res_anchor_from_map(ref, hash_index)
        if "kind" in result:
            mismatches.append(result)
            return None
        return result

    abort_if(signal)
    start_resolved = try_resolve(edit["hash_bounds"][0])
    end_resolved = try_resolve(edit["hash_bounds"][1])
    if not start_resolved or not end_resolved:
        if not start_resolved and end_resolved:
            start_mismatch = _find_last(
                mismatches, lambda m: m["ref"] is edit["hash_bounds"][0]
            )
            if start_mismatch and start_mismatch["kind"] == "not_found":
                start_mismatch["context"] = end_resolved
        elif start_resolved and not end_resolved:
            end_mismatch = _find_last(
                mismatches, lambda m: m["ref"] is edit["hash_bounds"][1]
            )
            if end_mismatch and end_mismatch["kind"] == "not_found":
                end_mismatch["context"] = start_resolved
        return {"resolved": None, "mismatches": mismatches}
    resolved = {
        "content_lines": edit["content_lines"],
        "hash_bounds": (start_resolved, end_resolved),
    }
    if "content_separators" in edit:
        resolved["content_separators"] = edit["content_separators"]
    return {"resolved": resolved, "mismatches": mismatches}


def resolve_anchor_line(ref: dict, file_lines, file_hashes, file_path=None) -> int:
    result = val_edit(
        {"hash_bounds": (ref, ref), "content_lines": []},
        file_lines,
        file_hashes,
        [],
        None,
    )
    if result["mismatches"] or not result["resolved"]:
        feedback = fmt_mismatch_with_hashes(result["mismatches"], file_lines, file_hashes, file_path)
        raise AnchorMismatchError(feedback["text"], feedback["hashes"], feedback["served_map"])
    return result["resolved"]["hash_bounds"][0]["line"]


class RangeStaleError(Exception):
    def __init__(self, message, range_hashes, range_served_map):
        super().__init__(message)
        self.name = "RangeStaleError"
        self.range_hashes = range_hashes
        self.range_served_map = range_served_map


class AnchorMismatchError(Exception):
    def __init__(self, message, feedback_hashes, feedback_map):
        super().__init__(message)
        self.name = "AnchorMismatchError"
        self.feedback_hashes = feedback_hashes
        self.feedback_map = feedback_map


def assert_range_served(resolved: dict, file_lines, file_hashes, served, file_path=None) -> None:
    _assert_aligned(file_lines, file_hashes, "assertRangeServed")
    start_line = resolved["hash_bounds"][0]["line"]
    end_line = resolved["hash_bounds"][1]["line"]
    mismatch_lines = []
    deletion = len(resolved["content_lines"]) == 0
    for line in range(start_line, end_line + 1):
        hash_value = file_hashes[line - 1]
        content = file_lines[line - 1]
        served_content = served.get(hash_value) if served is not None else None
        if served_content is None and deletion and line != start_line and line != end_line:
            continue
        if served_content is None or served_content != line_checksum(content):
            mismatch_lines.append(line)
    if not mismatch_lines:
        return
    range_length = end_line - start_line + 1
    shown_length = min(range_length, MAX_RANGE_STALE_LINES)
    rows = []
    shown_hashes = []
    shown_map = {}
    clipped_lines = []
    for line in range(start_line, start_line + shown_length):
        hash_value = file_hashes[line - 1]
        content = file_lines[line - 1]
        shown = clip_line(content)
        rows.append(fmt_row(hash_value, shown))
        if shown != content:
            clipped_lines.append(line)
            continue
        shown_hashes.append(hash_value)
        shown_map[hash_value] = line_checksum(content)
    location = f" in {file_path}" if file_path else ""
    range_description = f"the replaced range (lines {start_line}-{end_line}){location}"
    first = mismatch_lines[0]
    if len(mismatch_lines) == 1:
        mismatch_text = f"Line {first} of {range_description} was never shown or changed on disk"
    else:
        mismatch_text = (
            f"{len(mismatch_lines)} of {range_length} line(s) in {range_description} "
            "were never shown or changed on disk"
        )
    read_hint = f" on {file_path}" if file_path else ""
    if range_length > shown_length:
        cap_hint = (
            f"\n\n[The range has {range_length} lines; showing the first {shown_length}. "
            f"Call read(){read_hint} with offset={start_line + shown_length} to see the rest.]"
        )
    elif clipped_lines:
        which = f"Line {clipped_lines[0]} is" if len(clipped_lines) == 1 else f"Lines {', '.join(map(str, clipped_lines))} are"
        cap_hint = (
            f"\n\n[{which} clipped above and not editable from here; "
            f"call read(){read_hint} before editing.]"
        )
    else:
        cap_hint = "\n\nRetry with the fresh anchors above without a read."
    message = (
        f"[E_RANGE_STALE] {mismatch_text}. Current range with fresh anchors:\n\n"
        + "\n".join(rows)
        + cap_hint
    )
    raise RangeStaleError(message, shown_hashes, shown_map)
