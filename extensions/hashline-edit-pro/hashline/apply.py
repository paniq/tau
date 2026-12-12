"""Port of src/hashline/apply.ts — edit planning and application."""

from __future__ import annotations

from ..utils import abort_if, split_lines
from .resolve import (
    val_edit,
    strip_bare_prefixes,
    strip_diff_prefixes,
    swap_reversed_ranges,
    warn_unicode_esc,
    fmt_mismatch_with_hashes,
    fmt_region,
    fmt_row,
    AnchorMismatchError,
    assert_range_served,
)


def build_idx(content: str) -> dict:
    file_lines = split_lines(content)
    line_starts = []
    offset = 0
    for index in range(len(file_lines)):
        line_starts.append(offset)
        offset += len(file_lines[index])
        if index < len(file_lines) - 1:
            offset += 1
    return {"fileLines": file_lines, "lineStarts": line_starts}


def _res_to_span(edit: dict, content: str, line_index: dict):
    file_lines = line_index["fileLines"]
    line_starts = line_index["lineStarts"]

    start_line = edit["hash_bounds"][0]["line"]
    end_line = edit["hash_bounds"][1]["line"]
    original_lines = file_lines[start_line - 1 : end_line]
    content_unchanged = (
        len(original_lines) == len(edit["content_lines"])
        and all(line == edit["content_lines"][i] for i, line in enumerate(original_lines))
    )
    if content_unchanged and edit.get("content_separators") is None:
        return {
            "kind": "noop",
            "loc": edit["hash_bounds"][0]["hash"],
            "currentContent": "\n".join(original_lines),
        }

    if len(edit["content_lines"]) > 0:
        last_index = len(edit["content_lines"]) - 1
        last_replacement_line = edit["content_lines"][last_index]
        separators = edit.get("content_separators")
        last_ending = separators[last_index] if separators is not None and last_index < len(separators) else None
        ends_with_blank = len(last_replacement_line) == 0
        ends_at_eof_without_newline = end_line == len(file_lines) and not content.endswith("\n")
        replacement = "\n".join(edit["content_lines"])
        if ends_at_eof_without_newline and (ends_with_blank or last_ending is not None):
            replacement = replacement + "\n"
        return {
            "kind": "replace",
            "start": line_starts[start_line - 1],
            "end": line_starts[end_line - 1] + len(file_lines[end_line - 1]),
            "replacement": replacement,
        }

    if start_line == 1 and end_line == len(file_lines):
        return {"kind": "replace", "start": 0, "end": len(content), "replacement": ""}

    if end_line < len(file_lines):
        return {
            "kind": "replace",
            "start": line_starts[start_line - 1],
            "end": line_starts[end_line],
            "replacement": "",
        }

    if content.endswith("\n"):
        return {
            "kind": "replace",
            "start": line_starts[start_line - 1],
            "end": len(content),
            "replacement": "",
        }

    prev_line = file_lines[start_line - 2] if start_line >= 2 else None
    if prev_line is not None and len(prev_line) == 0:
        start = line_starts[start_line - 1]
    else:
        start = max(0, line_starts[start_line - 1] - 1)
    return {"kind": "replace", "start": start, "end": len(content), "replacement": ""}


def _assemble(content: str, span: dict, signal):
    abort_if(signal)
    return content[: span["start"]] + span["replacement"] + content[span["end"] :]


def plan_edit(content: str, edit: dict, precomputed_hashes, options=None) -> dict:
    options = options or {}
    signal = options.get("signal")
    abort_if(signal)
    file_lines = options.get("baseFileLines") or split_lines(content)
    line_index = {"fileLines": file_lines}
    file_hashes = precomputed_hashes
    warnings = []

    range_fixed = swap_reversed_ranges(edit, file_hashes, warnings)
    strip_warning = options.get("stripWarning")
    prefix_fixed = strip_diff_prefixes(
        strip_bare_prefixes(range_fixed, warnings, strip_warning),
        warnings,
        strip_warning,
    )

    result = val_edit(prefix_fixed, line_index["fileLines"], file_hashes, warnings, signal)
    initial_resolved = result["resolved"]
    mismatches = result["mismatches"]
    if mismatches or not initial_resolved:
        feedback = fmt_mismatch_with_hashes(
            mismatches, line_index["fileLines"], file_hashes, options.get("filePath")
        )
        raise AnchorMismatchError(feedback["text"], feedback["hashes"], feedback["served_map"])

    warn_unicode_esc(prefix_fixed, warnings)
    resolved = initial_resolved

    served = options.get("servedHashes")
    if served is not None:
        abort_if(signal)
        assert_range_served(resolved, line_index["fileLines"], file_hashes, served, options.get("filePath"))

    return {"resolved": resolved, "warnings": warnings}


def apply_edit(
    content: str,
    edit: dict,
    signal=None,
    precomputed_hashes=None,
    file_path=None,
    served_hashes=None,
    strip_warning=None,
):
    abort_if(signal)
    if precomputed_hashes is None:
        raise ValueError(
            "[E_BAD_SHAPE] applyEdit requires the file's allocated anchors; "
            "derive them via lineHashes(content, path) first."
        )
    planned = plan_edit(
        content,
        edit,
        precomputed_hashes,
        {
            "filePath": file_path,
            "servedHashes": served_hashes,
            "signal": signal,
            "stripWarning": strip_warning,
        },
    )
    line_index = build_idx(content)
    warnings = planned["warnings"]
    resolved = planned["resolved"]
    span_result = _res_to_span(resolved, content, line_index)
    if span_result["kind"] == "noop":
        out = {
            "content": content,
            "firstChangedLine": None,
            "lastChangedLine": None,
            "noopEdit": {"loc": span_result["loc"], "currentContent": span_result["currentContent"]},
        }
        if warnings:
            out["warnings"] = warnings
        return out

    result = _assemble(content, span_result, signal)
    rng = changed_range(content, result)
    out = {
        "content": result,
        "firstChangedLine": rng["firstChangedLine"] if rng else None,
        "lastChangedLine": rng["lastChangedLine"] if rng else None,
    }
    if warnings:
        out["warnings"] = warnings
    return out


def changed_range(original: str, result: str):
    if original == result:
        return None
    if len(original) == 0:
        return {"firstChangedLine": 1, "lastChangedLine": len(split_lines(result))}
    original_lines = split_lines(original)
    result_lines = split_lines(result)
    if len(original_lines) == len(result_lines) and all(
        line == result_lines[i] for i, line in enumerate(original_lines)
    ):
        return None
    min_len = min(len(original_lines), len(result_lines))
    first = 0
    while first < min_len and original_lines[first] == result_lines[first]:
        first += 1
    last_orig = len(original_lines) - 1
    last_res = len(result_lines) - 1
    while last_orig >= first and last_res >= first and original_lines[last_orig] == result_lines[last_res]:
        last_orig -= 1
        last_res -= 1
    return {"firstChangedLine": first + 1, "lastChangedLine": max(first, last_res) + 1}
