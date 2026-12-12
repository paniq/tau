"""Port of src/replace-match.ts — replace a fragment within a range of lines.

Builds a replace edit whose text is the range with every occurrence of `match` swapped
for `replacement`, after scanning the range for occurrences and identifier-isolation
violations. Reuses the replace pipeline (exec_pipeline + commit_edit).
"""

from __future__ import annotations

from ..constants import MAX_RANGE_STALE_LINES
from ..file_reader import read_norm_file
from ..hashline.hash import MAX_HASH_LINES
from ..hashline.parse import parse_hash_ref
from ..hashline.resolve import resolve_anchor_line, strip_anchor_row, fmt_region
from ..payload_contract import assert_replace_match_req, norm_req, replacement_fragment, single_line_match
from ..utils import literal_escape_hints, make_prepare_arguments, split_lines
from ..prompts import load_p, load_guidelines
from ..edit_common import (
    DEFAULT_EDIT_FLAGS,
    queued_edit,
    resolve_edit_target_with_requirement,
    throw_if_strict_input,
)
from ..payload_contract import build_replace_match_tool_schema
from .. import anchor_registry
from ..match_isolation import scan_match_range, not_isolated_message
from .replace import exec_pipeline, commit_edit

R_DESC = load_p("../tool-prompts/replace-match.md")
R_SNIPPET = load_p("../tool-prompts/replace-match-snippet.md")


def _guide():
    return load_guidelines("../tool-prompts/replace-match-guidelines.md")


def _lines_to_payload_text(lines) -> str:
    if not lines:
        return ""
    joined = "\n".join(lines)
    return f"{joined}\n" if lines[-1] == "" else joined


def _replacement_lines_for(raw: str):
    fragment = replacement_fragment(raw)
    return [""] if not fragment else fragment.split("\n")


def _replace_in_line(line: str, match_text: str, replacement_lines):
    lines = [""]
    cursor = 0
    replaced = False
    while True:
        found = line.find(match_text, cursor)
        if found < 0:
            break
        lines[-1] += line[cursor:found] + replacement_lines[0]
        for item in replacement_lines[1:]:
            lines.append(item)
        cursor = found + len(match_text)
        replaced = True
    if not replaced:
        return [line]
    lines[-1] += line[cursor:]
    return lines


def _parse_match_anchors(req):
    warnings = []
    frm = strip_anchor_row(req["replace_from"].strip(), "replace_from entry", warnings)
    to = strip_anchor_row(req["replace_to"].strip(), "replace_to entry", warnings)
    return {"from": parse_hash_ref(frm, warnings, "replace_from"), "to": parse_hash_ref(to, warnings, "replace_to")}, warnings


def _not_found_message(display_path, start, end, file_hashes, file_lines, match_text):
    range_length = end - start + 1
    shown_count = min(range_length, MAX_RANGE_STALE_LINES)
    shown = fmt_region(file_hashes[start - 1 : start - 1 + shown_count], file_lines[start - 1 : start - 1 + shown_count])
    more = (
        f"\n[The range has {range_length} lines; showing the first {shown_count}. "
        f"Call read with offset={start + shown_count} to see the rest.]"
        if range_length > shown_count
        else ""
    )
    range_label = f"line {start}" if start == end else f"lines {start}-{end}"
    advice = (
        "Copy only the fragment that changes from the served row (a trailing line break is accepted and dropped) "
        "and retry; for a whole-line rewrite use replace with the same anchors."
    )
    return (
        f'[E_SUBSTRING_NOT_FOUND] "match" was not found in {range_label} of {display_path}. Current rows:\n\n'
        f"{shown}{more}\n\n{advice}"
    )


def build_replace_match_edit(req, refs, preload, display_path):
    match_text = single_line_match(req["match"])
    fragment_lines = _replacement_lines_for(req["replacement"])
    file_lines = split_lines(preload["normalized"])
    from_line = resolve_anchor_line(refs["from"], file_lines, preload["fileHashes"], display_path)
    to_line = resolve_anchor_line(refs["to"], file_lines, preload["fileHashes"], display_path)
    start = min(from_line, to_line)
    end = max(from_line, to_line)
    range_lines = file_lines[start - 1 : end]
    scan = scan_match_range(range_lines, preload["fileHashes"][start - 1 : end], match_text, start)
    if scan["occurrences"] == 0:
        raise ValueError(_not_found_message(display_path, start, end, preload["fileHashes"], file_lines, match_text))
    if req.get("allowEmbeddedMatch") is not True and scan["violations"]:
        raise ValueError(not_isolated_message(match_text, display_path, start, end, scan))
    replacement_lines = []
    for line in range_lines:
        replacement_lines.extend(_replace_in_line(line, match_text, fragment_lines))
    replacement = _lines_to_payload_text(replacement_lines)
    start_ref = refs["from"] if from_line <= to_line else refs["to"]
    end_ref = refs["to"] if from_line <= to_line else refs["from"]
    return {"editParams": {"remove_from": start_ref["hash"], "remove_to": end_ref["hash"], "text": replacement}}


def reg_replace_match(api, flags=None):
    flags = flags or DEFAULT_EDIT_FLAGS
    from ..edit_common import with_replace_match_prompts

    prompted = with_replace_match_prompts({"description": R_DESC, "snippet": R_SNIPPET, "guidelines": _guide()}, flags)
    parameters = build_replace_match_tool_schema(flags.get("requirePath", False))

    def execute(tool_call_id, params, signal=None, on_update=None, ctx=None):
        cwd = (ctx or {}).get("cwd") if isinstance(ctx, dict) else getattr(ctx, "cwd", None)
        canonical = norm_req(params, "replace")
        assert_replace_match_req(canonical)
        refs, warnings = _parse_match_anchors(canonical)
        throw_if_strict_input(warnings)
        hints = [*literal_escape_hints([canonical["match"]], "match"), *literal_escape_hints([canonical["replacement"]], "replacement")]
        target_path = resolve_edit_target_with_requirement(
            remove_from=canonical["replace_from"],
            remove_to=canonical["replace_to"],
            provided_path=canonical.get("path"),
            cwd=cwd,
        )
        from ..batch import batch_member_for, execute_batch_member

        member = batch_member_for(tool_call_id)

        def work(absolute, resolved):
            if member is not None:
                return execute_batch_member(member, target_path, resolved, cwd, signal)
            return _run(canonical, refs, target_path, cwd, signal, absolute, resolved, [*warnings, *hints])

        return queued_edit(target_path, cwd, signal, work)

    return {
        "name": "replace_match",
        "label": "Replace Match",
        "description": prompted["description"],
        "promptSnippet": prompted["snippet"],
        "promptGuidelines": prompted["guidelines"],
        "prepareArguments": make_prepare_arguments("replace"),
        "parameters": parameters,
        "executionMode": "sequential",
        "execute": execute,
    }


def _run(req, refs, target_path, cwd, signal, absolute, resolved, prefix_warnings):
    from .. import hash_store

    norm = read_norm_file(target_path, cwd, {"signal": signal, "maxLines": MAX_HASH_LINES, "store": hash_store.load_hash_store()})
    plan = build_replace_match_edit(req, refs, norm, target_path)
    pipe = exec_pipeline(target_path, plan["editParams"], cwd, {"signal": signal})
    return commit_edit(pipe, absolute, resolved, [plan["editParams"]["remove_from"], plan["editParams"]["remove_to"]], prefix_warnings, signal)
