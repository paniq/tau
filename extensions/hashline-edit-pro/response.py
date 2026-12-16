"""Port of src/replace-response.ts — tool-result text and details for edit tools.

The model-facing text of an edit is a one-line summary ("Successfully replaced in
<path>. Added N line(s), removed M line(s).") followed by the anchored diff of the changed
range, so the model can see which lines its anchors hit. The same diff, unclipped, lives in
``details`` for the TUI, and ``details.metrics`` is what lets the TUI recognise an applied
edit and draw the numbered gutter.
"""

from __future__ import annotations

from .hashline.hash import HASH_SEP
from .replace_diff import gen_diff, gen_patch

from .edit_fidelity import annotate_literal_escape_hints, dedupe_literal_escape_hints, fidelity_hints
from .utils import clip_line, vis_lines


def build_metrics(
    classification,
    edits_attempted,
    noop_edits_count,
    warnings_count,
    first_changed_line=None,
    last_changed_line=None,
    added_lines=None,
    removed_lines=None,
):
    metrics = {
        "edits_attempted": edits_attempted,
        "edits_noop": noop_edits_count,
        "warnings": warnings_count,
        "classification": classification,
    }
    if classification == "applied" and first_changed_line is not None and last_changed_line is not None:
        metrics["changed_lines"] = {"first": first_changed_line, "last": last_changed_line}
    if added_lines is not None:
        metrics["added_lines"] = added_lines
    if removed_lines is not None:
        metrics["removed_lines"] = removed_lines
    return metrics


def _warn_block(warnings):
    if not warnings:
        return ""
    return "\n\nWarnings:\n" + "\n".join(warnings)


def _hint_block(hints):
    if not hints:
        return ""
    return "\n\nHints:\n" + "\n".join(hints)

ECHO_MAX_LINES = 80
ECHO_MAX_BYTES = 8 * 1024


def echo_diff(diff: str, max_lines: int = ECHO_MAX_LINES, max_bytes: int = ECHO_MAX_BYTES) -> str:
    """The anchored diff rows an edit result echoes back to the model, clipped to a budget.

    Returns "" when there is nothing to echo. When the diff is bigger than the budget the echo
    keeps its head and ends with a marker saying how many lines were dropped.
    """
    if not diff:
        return ""
    lines = diff.split("\n")
    if len(lines) <= max_lines and len(diff.encode("utf-8")) <= max_bytes:
        return diff
    kept = []
    used = 0
    for line in lines:
        row = len(line.encode("utf-8")) + 1
        if len(kept) >= max_lines or used + row > max_bytes:
            break
        kept.append(line)
        used += row
    omitted = len(lines) - len(kept)
    kept.append(f"... [{omitted} more diff line(s) not shown. Call read to see the current file.]")
    return "\n".join(kept)


def echo_block(diff: str) -> str:
    """Summary-line companion: the echoed diff with a one-line legend, or "" if empty."""
    echoed = echo_diff(diff)
    if not echoed:
        return ""
    return "\n\nDiff (- removed, + added, space unchanged):\n" + echoed


def split_notices(notices):
    warnings: list = []
    hints: list = []
    for notice in notices or []:
        (hints if notice.startswith("[H_") else warnings).append(notice)
    return warnings, hints


def build_noop(path, noop_edit, snapshot_id, edit_meta, warnings, noop_noun="Replacement"):
    """(text, details) for an edit that produced identical content."""
    if noop_edit:
        noop_details_text = (
            f"{noop_noun} for {noop_edit['loc']} is identical to current content:\n"
            f"  {noop_edit['loc']}: {clip_line(noop_edit['currentContent'])}"
        )
    else:
        noop_details_text = "The edit produced identical content."
    notice_warnings, hints = split_notices(warnings)
    text = (
        f"No changes made to {path}\nClassification: noop\n{noop_details_text}"
        + _warn_block(notice_warnings)
        + _hint_block(hints)
    )
    details = {
        "diff": "",
        "patch": "",
        "snapshotId": snapshot_id,
        "classification": "noop",
        "metrics": build_metrics(
            "noop", edit_meta["edits_attempted"], edit_meta["noop_edits_count"], len(notice_warnings)
        ),
    }
    if snapshot_id is None:
        details.pop("snapshotId")
    if notice_warnings:
        details["warnings"] = list(notice_warnings)
    if hints:
        details["hints"] = list(hints)
    return text, details


def build_changed(
    path,
    original_normalized,
    original_hashes,
    result,
    result_hashes,
    warnings,
    snapshot_id,
    edit_meta,
    spans=None,
    verb="replaced",
    diff_context_lines=1,
    fidelity_options=None,
):
    """(text, details) for an edit that changed the file."""
    result_lines = vis_lines(result)
    diff_result = gen_diff(
        original_normalized, result, diff_context_lines, result_hashes, original_hashes, None, spans
    )
    added_lines = edit_meta["added_lines"]
    removed_lines = edit_meta["removed_lines"]
    opts = fidelity_options or {}
    separator_moved = opts.get("separatorMoved", verb in ("inserted", "edited"))
    indent_hints_on = opts.get("indentHints", verb not in ("copied", "moved"))
    fidelity = fidelity_hints(
        original_normalized,
        result,
        spans,
        original_hashes,
        {"separatorMoved": separator_moved, "indentHints": indent_hints_on, "resultHashes": result_hashes},
    )
    all_notices = [*(warnings or []), *fidelity] if fidelity else list(warnings or [])
    notice_warnings, hints = split_notices(all_notices)
    hints = dedupe_literal_escape_hints(annotate_literal_escape_hints(hints, result, spans, result_hashes))
    notices_block = _warn_block(notice_warnings) + _hint_block(hints)
    success_prefix = f"Successfully {verb} in {path}."
    if added_lines > 0 or removed_lines > 0:
        line_summary = f" Added {added_lines} line(s), removed {removed_lines} line(s)."
    else:
        line_summary = ""
    echo = echo_block(diff_result["diff"])
    if not result_lines:
        empty_anchor = result_hashes[0] if result_hashes else None
        if empty_anchor is not None:
            head = f"File is empty. Use replace on {empty_anchor}{HASH_SEP} to insert content."
        else:
            head = "File is empty. Use replace to insert content."
    else:
        head = f"{success_prefix}{line_summary}"
    text = f"{head}{echo}{notices_block}"
    first_changed_line = edit_meta.get("first_changed_line")
    if first_changed_line is None:
        first_changed_line = diff_result.get("firstChangedLine")
    patch_result = gen_patch(path, original_normalized, result)
    details = {
        "diff": diff_result["diff"],
        "patch": patch_result["patch"],
        "snapshotId": snapshot_id,
        "metrics": build_metrics(
            "applied",
            edit_meta["edits_attempted"],
            edit_meta["noop_edits_count"],
            len(notice_warnings),
            first_changed_line,
            edit_meta.get("last_changed_line"),
            added_lines,
            removed_lines,
        ),
        "diffLineNumbers": [line if line is not None else None for line in diff_result["lineNumbers"]],
    }
    if snapshot_id is None:
        details.pop("snapshotId")
    if first_changed_line is None:
        details.pop("firstChangedLine", None)
    if patch_result["truncated"]:
        details["patchTruncated"] = True
    if notice_warnings:
        details["warnings"] = list(notice_warnings)
    if hints:
        details["hints"] = list(hints)
    return text, details


def build_cross_move_response(source_display, dest_display, source_details, dest_details, moved_lines, warnings):
    """(text, details) for a cross-file move: both diffs and patches combined."""
    from tau.coding_agent.tools.truncate import DEFAULT_MAX_BYTES, DEFAULT_MAX_LINES, format_size, truncate_head

    warning_block = _warn_block(warnings)
    raw_diff = (
        f"--- {source_display} ---\n{source_details.get('diff', '')}\n\n"
        f"--- {dest_display} ---\n{dest_details.get('diff', '')}"
    )
    diff_truncation = truncate_head(raw_diff)
    if diff_truncation.truncated:
        diff = (
            f"{diff_truncation.content}\n[Cross-file move diff truncated at {DEFAULT_MAX_LINES} lines or "
            f"{format_size(DEFAULT_MAX_BYTES)}; use read to see each file.]"
        )
    else:
        diff = diff_truncation.content
    raw_patch = "\n".join(
        patch for patch in (source_details.get("patch", ""), dest_details.get("patch", "")) if patch
    )
    patch_truncation = truncate_head(raw_patch)
    if patch_truncation.truncated:
        patch = (
            f"{patch_truncation.content}\n... [cross-file move patch truncated at {DEFAULT_MAX_LINES} lines or "
            f"{format_size(DEFAULT_MAX_BYTES)}; the patch cannot be applied as-is. Use read to see the full files.]"
        )
    else:
        patch = raw_patch
    patch_truncated = (
        patch_truncation.truncated
        or source_details.get("patchTruncated") is True
        or dest_details.get("patchTruncated") is True
    )
    details = {
        "diff": diff,
        "patch": patch,
        "firstChangedLine": dest_details.get("firstChangedLine"),
        "snapshotId": dest_details.get("snapshotId"),
        "metrics": build_metrics("applied", 1, 0, len(warnings), added_lines=moved_lines, removed_lines=moved_lines),
    }
    if dest_details.get("firstChangedLine") is None:
        details.pop("firstChangedLine")
    if dest_details.get("snapshotId") is None:
        details.pop("snapshotId")
    if patch_truncated:
        details["patchTruncated"] = True
    if warnings:
        details["warnings"] = list(warnings)
    text = (
        f"Successfully moved {moved_lines} line(s) from {source_display} to {dest_display}."
        + echo_block(details["diff"])
        + warning_block
    )
    return text, details