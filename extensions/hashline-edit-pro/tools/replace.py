"""Port of src/replace.ts — the anchored replace tool (self-contained pipeline).

Skips the node build's batch planner and structured/TUI render layers; the edit runs
directly: resolve target -> read -> apply edit -> persist undo -> write -> anchored diff.
"""

from __future__ import annotations

import os

from ..constants import MAX_RANGE_STALE_LINES
from ..file_reader import read_norm_file, safe_snap_id
from ..hashline.apply import apply_edit, changed_range
from ..hashline.hash import line_hashes, MAX_HASH_LINES
from ..hashline.resolve import res_edit, preserve_deletion_separators
from ..hashline.hasher import line_checksum
from ..hashline.parse import parse_text
from ..normalize import restore_endings, strip_bom, to_lf
from ..line_endings import join_separators, separators_for_spans, apply_ending_overrides, split_separators
from ..paths import to_cwd, to_display_path
from ..utils import (
    abort_if,
    assert_byte_limit,
    is_rec,
    make_prepare_arguments,
    map_io_error,
    split_lines,
    literal_escape_hints,
    cnt_diff,
)
from ..prompts import load_p, load_guidelines
from ..edit_common import (
    with_replace_prompts,
    DEFAULT_EDIT_FLAGS,
    resolve_edit_target_with_requirement,
    throw_if_strict_input,
    queued_edit,
)
from ..payload_contract import assert_req, norm_req, build_edit_tool_schema
from ..fs_write import write_atomic, resolve_in_cwd
from .. import anchor_registry, pre_edit_snapshot
from .. import hash_store
from ..served import serve_rows, served_hashes_from_diff
from ..replace_diff import gen_diff, spans_from_hashes
from ..config import get_diff_context_lines

R_DESC = load_p("../tool-prompts/replace.md")
R_SNIPPET = load_p("../tool-prompts/replace-snippet.md")


def _replace_guide():
    return load_guidelines("../tool-prompts/replace-guidelines.md")


def hash_span(hashes, frm, to):
    a = hashes.index(frm) if frm in hashes else -1
    b = hashes.index(to) if to in hashes else -1
    if a < 0 or b < 0:
        return None
    return [min(a, b), max(a, b)]


def span_for_edit(original_hashes, frm, to, result_content):
    span = hash_span(original_hashes, frm, to)
    if not span:
        return None
    replacement_count = len(split_lines(result_content)) - (len(original_hashes) - (span[1] - span[0] + 1))
    return {"start": span[0], "end": span[1], "replacementCount": replacement_count}


def _build_h_edit(params):
    edit_warnings = []
    edit = res_edit(
        {"remove_from": params["remove_from"], "remove_to": params["remove_to"], "text": params["text"]},
        edit_warnings,
    )
    return edit, edit_warnings


def exec_pipeline(target_path, params, cwd, options=None):
    options = options or {}
    dry = options.get("noPersist") is True
    edit, edit_warnings = _build_h_edit(params)
    store = options.get("store") or hash_store.load_hash_store()
    resolved = resolve_in_cwd(to_cwd(target_path, cwd), cwd)["resolved"]
    served = options.get("served")
    if served is None:
        served = anchor_registry.served_for_path(resolved)
    norm = read_norm_file(
        target_path,
        cwd,
        {
            "signal": options.get("signal"),
            "maxLines": MAX_HASH_LINES,
            "store": store,
            "noPersist": options.get("noPersist"),
            # A pipeline that will not write must not claim anchors either: call previews
            # stream these while arguments arrive, and must leave the registry untouched.
            "dryRun": dry,
        },
    )
    original_normalized = norm["normalized"]
    original_hashes = norm["fileHashes"]
    absolute_path = norm["absolutePath"]
    display_path = to_display_path(cwd, absolute_path, target_path)
    original_lines = split_lines(original_normalized)

    effective_edit = preserve_deletion_separators(edit, original_lines, original_hashes)
    anchor_result = apply_edit(
        original_normalized,
        effective_edit,
        options.get("signal"),
        original_hashes,
        display_path,
        served,
    )
    result = anchor_result["content"]
    is_noop = result == original_normalized

    span = None if is_noop else span_for_edit(original_hashes, effective_edit["hash_bounds"][0]["hash"], effective_edit["hash_bounds"][1]["hash"], result)
    spans = [span] if span else None

    if is_noop:
        total_added_lines = total_removed_lines = 0
    else:
        total_removed_lines = (span["end"] - span["start"] + 1) if span else 0
        total_added_lines = len(effective_edit["content_lines"])
    result_hashes = (
        original_hashes
        if is_noop
        else line_hashes(
            result,
            absolute_path,
            previous={"content": original_normalized, "hashes": original_hashes, **({"spans": spans} if spans else {})},
            store=store,
            persist=False,
            # Display-only: commit_edit allocates for real once the file is written. Claiming
            # anchors here would free the target's anchor even when the edit is later rejected.
            dry_run=True,
        )
    )
    warnings = [*edit_warnings, *(anchor_result.get("warnings") or [])]
    throw_if_strict_input(warnings)
    return {
        "path": display_path,
        "originalNormalized": original_normalized,
        "result": result,
        "bom": norm["bom"],
        "originalEnding": norm["originalEnding"],
        "originalSeparators": norm["endingSeparators"],
        "hadUtf8DecodeErrors": norm.get("hadUtf8DecodeErrors"),
        "warnings": warnings,
        "noopEdit": anchor_result.get("noopEdit"),
        "firstChangedLine": anchor_result.get("firstChangedLine"),
        "lastChangedLine": anchor_result.get("lastChangedLine"),
        "resultHashes": result_hashes,
        "totalAddedLines": total_added_lines,
        "totalRemovedLines": total_removed_lines,
        "originalHashes": original_hashes,
        "identity": norm["identity"],
        "spans": spans,
        "contentSeparators": effective_edit.get("content_separators"),
        "absolutePath": absolute_path,
        "resolved": resolved,
    }


def _final_file_bytes(pipe, span):
    result_separators = None
    if span:
        result_separators = separators_for_spans(
            pipe["originalSeparators"], len(pipe["originalHashes"]), [span], pipe["result"], pipe["originalEnding"], split_lines(pipe["originalNormalized"])
        )
        apply_ending_overrides(result_separators, span["start"], pipe.get("contentSeparators"))
    if result_separators is not None:
        return pipe["bom"] + join_separators(pipe["result"], result_separators), result_separators
    return pipe["bom"] + restore_endings(pipe["result"], pipe["originalEnding"]), None


def file_state_since_read(mutation_target_path, display_path, expected_normalized, signal=None):
    """Compare the file on disk with the content the edit was built on (port of commit.ts)."""
    abort_if(signal)
    try:
        with open(mutation_target_path, "r", encoding="utf-8", errors="replace") as handle:
            raw = handle.read()
    except FileNotFoundError:
        return "deleted"
    except PermissionError as error:
        raise ValueError(f"[E_ACCESS] File is not readable: {display_path}") from error
    except OSError as error:
        import errno

        if getattr(error, "errno", None) == errno.ELOOP:
            raise ValueError(f"[E_ACCESS] Too many symbolic links while resolving: {display_path}") from error
        raise map_io_error(error, "read", display_path) from error
    return "unchanged" if to_lf(strip_bom(raw)[1]) == expected_normalized else "changed"


def commit_edit(
    pipe,
    absolute_path,
    mutation_target_path,
    edit_anchors,
    prefix_warnings,
    signal,
    verb="replaced",
    noop_noun="Replacement",
    folded_anchor_lines=0,
):
    from tau.agent_core.agent_loop import AgentToolResult
    from tau.ai.types import TextContent
    from ..response import build_changed, build_noop

    warnings = [*prefix_warnings, *pipe["warnings"]]
    span = pipe["spans"][0] if pipe.get("spans") else (
        span_for_edit(pipe["originalHashes"], edit_anchors[0], edit_anchors[1], pipe["result"]) if edit_anchors else None
    )
    final_bytes, result_separators = _final_file_bytes(pipe, span)

    # Identical content AND identical bytes is a noop; identical content with
    # different bytes (separator normalization) still commits the byte fix.
    content_unchanged = pipe["result"] == pipe["originalNormalized"]
    original_bytes = pipe["bom"] + join_separators(pipe["originalNormalized"], pipe["originalSeparators"])
    if content_unchanged and (span is None or final_bytes == original_bytes):
        text, details = build_noop(
            pipe["path"],
            pipe.get("noopEdit"),
            safe_snap_id(absolute_path, "noop edit"),
            {"edits_attempted": 1, "noop_edits_count": 1 if pipe.get("noopEdit") else 0},
            warnings,
            noop_noun=noop_noun,
        )
        return AgentToolResult(content=[TextContent(text=text)], details=details)


    pre_edit_snapshot.record_pre_edit_snapshot(
        {
            "absolutePath": mutation_target_path,
            "normalized": pipe["originalNormalized"],
            "bom": pipe["bom"],
            "originalEnding": pipe["originalEnding"],
            "endingSeparators": pipe["originalSeparators"],
            "fileHashes": pipe["originalHashes"],
            "hadUtf8DecodeErrors": bool(pipe.get("hadUtf8DecodeErrors")),
            "identity": pipe["identity"],
            "served": anchor_registry.served_for_path(mutation_target_path),
        }
    )

    assert_byte_limit(final_bytes, pipe["path"])

    if pipe.get("hadUtf8DecodeErrors"):
        warnings.append("Non-UTF-8 bytes were shown as U+FFFD; this edit rewrote the file as UTF-8.")

    state = file_state_since_read(mutation_target_path, pipe["path"], pipe["originalNormalized"], signal)
    if state == "deleted":
        raise ValueError("[E_OP_ABORTED] Edit aborted: the file was deleted after the edit started.")
    if state == "changed":
        raise ValueError(
            "[E_OP_ABORTED] Edit aborted: the file changed after the edit started. Call read for fresh anchors and retry."
        )

    store = hash_store.load_hash_store()
    # Persist undo before writing; keep the previous entry so a failed write can put it back.
    previous_undo = None
    try:
        previous_undo = hash_store.get_undo_entry(store, mutation_target_path)
        hash_store.upsert_undo(
            store,
            mutation_target_path,
            {
                "content": pipe["originalNormalized"],
                "bom": pipe["bom"],
                "ending": pipe["originalEnding"],
                "hashes": pipe["originalHashes"],
                "resultContent": pipe["result"],
                **({"resultSeparators": result_separators} if result_separators else {}),
            },
        )
    except Exception as error:
        raise ValueError(f"[E_UNDO_UNAVAILABLE] Could not persist undo history for {pipe['path']}.") from error
    try:
        abort_if(signal)
        write_atomic(absolute_path, final_bytes, pipe["identity"])
    except BaseException:
        try:
            if previous_undo is not None:
                hash_store.upsert_undo(store, mutation_target_path, previous_undo)
            else:
                hash_store.delete_undo(store, mutation_target_path)
        except Exception:
            pass
        raise

    # Finalize result anchors.
    result_hashes = line_hashes(
        pipe["result"],
        mutation_target_path,
        previous={"content": pipe["originalNormalized"], "hashes": pipe["originalHashes"], **({"spans": [span]} if span else {})},
        store=store,
    )
    reclaim = anchor_registry.format_anchor_reclaim_notice(anchor_registry.take_reclaimed_paths())
    if reclaim:
        warnings.append(reclaim)
    text, details = build_changed(
        pipe["path"],
        pipe["originalNormalized"],
        pipe["originalHashes"],
        pipe["result"],
        result_hashes,
        warnings,
        safe_snap_id(absolute_path, "post-edit"),
        {
            "edits_attempted": 1,
            "noop_edits_count": 1 if pipe.get("noopEdit") else 0,
            "first_changed_line": pipe.get("firstChangedLine"),
            "last_changed_line": pipe.get("lastChangedLine"),
            "added_lines": max(0, pipe.get("totalAddedLines", 0) - folded_anchor_lines),
            "removed_lines": max(0, pipe.get("totalRemovedLines", 0) - folded_anchor_lines),
        },
        spans=[span] if span else None,
        verb=verb,
        diff_context_lines=get_diff_context_lines(),
    )
    serve_rows(
        mutation_target_path, result_hashes, split_lines(pipe["result"]), served_hashes_from_diff(details["diff"])
    )
    return AgentToolResult(content=[TextContent(text=text)], details=details)


def reg_replace(api, flags=None):
    flags = flags or DEFAULT_EDIT_FLAGS
    prompted = with_replace_prompts({"description": R_DESC, "snippet": R_SNIPPET, "guidelines": _replace_guide()}, flags)
    parameters = build_edit_tool_schema(flags.get("requirePath", False))

    def prepare_replace_arguments(args):
        from ..utils import normalize_request

        prepared = normalize_request(args, "remove")
        if is_rec(prepared) and not isinstance(prepared.get("text"), str) and ("match" in prepared or "replacement" in prepared):
            raise ValueError(
                '[E_BAD_SHAPE] Replace request received "match"/"replacement" instead of "remove_from"/"remove_to"/"text". '
                "To change part of a line, call replace_match."
            )
        return prepared

    def execute(tool_call_id, params, signal=None, on_update=None, ctx=None):
        cwd = (ctx or {}).get("cwd") if isinstance(ctx, dict) else getattr(ctx, "cwd", None)
        canonical = norm_req(params, "remove")
        assert_req(canonical)
        literal_escapes = literal_escape_hints([canonical["text"]], "text")
        target_path = resolve_edit_target_with_requirement(
            remove_from=canonical["remove_from"],
            remove_to=canonical["remove_to"],
            provided_path=canonical.get("path"),
            cwd=cwd,
        )
        from ..batch import batch_member_for, execute_batch_member

        member = batch_member_for(tool_call_id)

        def work(absolute, resolved):
            if member is not None:
                return execute_batch_member(member, target_path, resolved, cwd, signal)
            return _run(target_path, canonical, cwd, signal, absolute, resolved, literal_escapes)

        return queued_edit(target_path, cwd, signal, work)

    return {
        "name": "replace",
        "label": "Replace",
        "description": prompted["description"],
        "promptSnippet": prompted["snippet"],
        "promptGuidelines": prompted["guidelines"],
        "prepareArguments": prepare_replace_arguments,
        "parameters": parameters,
        "executionMode": "sequential",
        "execute": execute,
    }


def _run(target_path, params, cwd, signal, absolute_path, mutation_target_path, prefix_warnings):
    pipe = exec_pipeline(target_path, params, cwd, {"signal": signal})
    return commit_edit(pipe, absolute_path, mutation_target_path, [params["remove_from"], params["remove_to"]], prefix_warnings, signal)
