"""Port of src/copy-move.ts — copy/move a range of lines to an anchor destination.

Same-file transfers build one edit that relocates/duplicates the block. Cross-file
transfers insert the block into the destination at the anchor and (for move) delete it
from the source. Line-ending overrides and paired cross-file undo are simplified: each
commit records its own undo entry.
"""

from __future__ import annotations

from ..file_reader import read_norm_file
from ..hashline.hash import MAX_HASH_LINES
from ..hashline.parse import parse_hash_ref
from ..hashline.resolve import resolve_anchor_line, strip_anchor_row
from ..utils import make_prepare_arguments, split_lines
from ..prompts import load_p, load_guidelines
from ..edit_common import DEFAULT_EDIT_FLAGS, queued_edit, resolve_edit_target
from ..payload_contract import assert_transfer_req, norm_req, build_transfer_tool_schema
from .. import anchor_registry
from .. import hash_store, pre_edit_snapshot
from .replace import exec_pipeline, commit_edit

R_DESC = load_p("../tool-prompts/copy.md")
C_SNIPPET = load_p("../tool-prompts/copy-snippet.md")
M_DESC = load_p("../tool-prompts/move.md")
M_SNIPPET = load_p("../tool-prompts/move-snippet.md")
COPY_GUIDE = load_guidelines("../tool-prompts/copy-guidelines.md")
MOVE_GUIDE = load_guidelines("../tool-prompts/move-guidelines.md")
TRANSFER_GUIDE = load_guidelines("../tool-prompts/transfer-guidelines.md")


def _parse_transfer_anchors(req):
    warnings = []
    frm = strip_anchor_row(req["source_from"].strip(), "source_from entry", warnings)
    to = strip_anchor_row(req["source_to"].strip(), "source_to entry", warnings)
    anchor = strip_anchor_row(req["anchor"].strip(), "anchor entry", warnings)
    refs = {
        "sourceFrom": parse_hash_ref(frm, warnings, "source_from"),
        "sourceTo": parse_hash_ref(to, warnings, "source_to"),
        "anchor": parse_hash_ref(anchor, warnings, "anchor"),
        "direction": req["direction"],
    }
    return refs, warnings


def _build_single_file_edit(kind, refs, preload, display_path):
    """Same-file copy/move as one edit (port of buildTransferEdit's core)."""
    if not preload["normalized"]:
        raise ValueError("[E_BAD_SHAPE] The file is empty, so there are no lines to copy or move; use insert or replace to seed content.")
    file_lines = split_lines(preload["normalized"])
    hashes = preload["fileHashes"]
    from_line = resolve_anchor_line(refs["sourceFrom"], file_lines, hashes, display_path)
    to_line = resolve_anchor_line(refs["sourceTo"], file_lines, hashes, display_path)
    source_start = min(from_line, to_line)
    source_end = max(from_line, to_line)
    anchor_line = resolve_anchor_line(refs["anchor"], file_lines, hashes, display_path)
    insert_line = anchor_line if refs["direction"] == "after" else anchor_line - 1
    if source_start <= insert_line < source_end:
        raise ValueError(
            f'[E_BAD_SHAPE] "anchor" resolves to line {anchor_line}, which places the block inside the source '
            f"range (lines {source_start}-{source_end}). Use a line outside the source range."
        )
    source_lines = file_lines[source_start - 1 : source_end]

    if kind == "copy":
        anchor_hash = hashes[anchor_line - 1]
        text = (
            [file_lines[anchor_line - 1], *source_lines]
            if refs["direction"] == "after"
            else [*source_lines, file_lines[anchor_line - 1]]
        )
        return {"remove_from": anchor_hash, "remove_to": anchor_hash, "text": text}

    if insert_line < source_start:
        replaced_start = insert_line + 1
        replaced_end = source_end
        text = [*source_lines, *file_lines[insert_line : source_start - 1]]
    else:
        replaced_start = source_start
        replaced_end = insert_line
        text = [*file_lines[source_end:insert_line], *source_lines]
    return {"remove_from": hashes[replaced_start - 1], "remove_to": hashes[replaced_end - 1], "text": text}


def _build_cross_edits(kind, refs, source_preload, dest_preload, source_display, dest_display):
    """Cross-file: insert the block into the destination; for move also delete from source."""
    source_lines = split_lines(source_preload["normalized"])
    dest_lines = split_lines(dest_preload["normalized"])
    source_hashes = source_preload["fileHashes"]
    dest_hashes = dest_preload["fileHashes"]

    from_line = resolve_anchor_line(refs["sourceFrom"], source_lines, source_hashes, source_display)
    to_line = resolve_anchor_line(refs["sourceTo"], source_lines, source_hashes, source_display)
    source_start = min(from_line, to_line)
    source_end = max(from_line, to_line)
    anchor_line = resolve_anchor_line(refs["anchor"], dest_lines, dest_hashes, dest_display)
    insert_line = anchor_line if refs["direction"] == "after" else anchor_line - 1
    if source_start <= insert_line < source_end and source_preload is dest_preload:
        raise ValueError("[E_BAD_SHAPE] The anchor places the block inside the source range.")

    moved = source_lines[source_start - 1 : source_end]
    if not dest_preload["normalized"]:
        destination_edit = {"remove_from": dest_hashes[0], "remove_to": dest_hashes[0], "text": list(moved)}
    elif refs["direction"] == "after":
        destination_edit = {
            "remove_from": dest_hashes[anchor_line - 1],
            "remove_to": dest_hashes[anchor_line - 1],
            "text": [dest_lines[anchor_line - 1], *moved],
        }
    else:
        destination_edit = {
            "remove_from": dest_hashes[anchor_line - 1],
            "remove_to": dest_hashes[anchor_line - 1],
            "text": [*moved, dest_lines[anchor_line - 1]],
        }
    source_edit = None
    if kind == "move":
        source_edit = {"remove_from": source_hashes[source_start - 1], "remove_to": source_hashes[source_end - 1], "text": []}
    return destination_edit, source_edit


def _make_execute(kind, flags):
    desc = R_DESC if kind == "copy" else M_DESC
    snippet = C_SNIPPET if kind == "copy" else M_SNIPPET
    guide = COPY_GUIDE if kind == "copy" else MOVE_GUIDE
    from ..edit_common import with_transfer_prompts

    prompted = with_transfer_prompts({"description": desc, "snippet": snippet, "guidelines": guide}, flags)
    parameters = build_transfer_tool_schema(flags.get("requirePath", False))

    def execute(tool_call_id, params, signal=None, on_update=None, ctx=None):
        cwd = (ctx or {}).get("cwd") if isinstance(ctx, dict) else getattr(ctx, "cwd", None)
        canonical = norm_req(params)
        assert_transfer_req(canonical)
        refs, warnings = _parse_transfer_anchors(canonical)
        source_path = resolve_edit_target(canonical["source_from"], canonical["source_to"])
        dest_path = resolve_edit_target(canonical["anchor"])
        from ..batch import batch_member_for, execute_batch_member

        member = batch_member_for(tool_call_id)

        def work(absolute, resolved):
            if member is not None:
                return execute_batch_member(member, source_path, resolved, cwd, signal)
            return _run(kind, refs, source_path, dest_path, cwd, signal, absolute, resolved, warnings, canonical.get("path"))

        return queued_edit(source_path, cwd, signal, work)

    return {
        "name": kind,
        "label": "Copy" if kind == "copy" else "Move",
        "description": prompted["description"],
        "promptSnippet": prompted["snippet"],
        "promptGuidelines": prompted["guidelines"],
        "prepareArguments": make_prepare_arguments("remove"),
        "parameters": parameters,
        "executionMode": "sequential",
        "execute": execute,
    }


def _run(kind, refs, source_path, dest_path, cwd, signal, absolute, resolved, warnings, provided_path):
    store = hash_store.load_hash_store()
    if _same_path(source_path, dest_path):
        preload = read_norm_file(source_path, cwd, {"signal": signal, "maxLines": MAX_HASH_LINES, "store": store})
        edit = _build_single_file_edit(kind, refs, preload, source_path)
        pipe = exec_pipeline(source_path, edit, cwd, {"signal": signal})
        verb = "copied" if kind == "copy" else "moved"
        noop_noun = "Copy" if kind == "copy" else "Move"
        return commit_edit(
            pipe, absolute, resolved, [edit["remove_from"], edit["remove_to"]], warnings, signal,
            verb=verb, noop_noun=noop_noun,
        )

    # Cross-file. A copy may reuse the source's pre-edit snapshot as its
    # preload when every anchor the model sent is present in the snapshot
    # (port of prepareCrossTransfer's snapshotPreload).
    source_preload = None
    if kind == "copy":
        candidate = pre_edit_snapshot.pre_edit_snapshot_for(source_path)
        if (
            candidate is not None
            and refs["sourceFrom"]["hash"] in candidate["fileHashes"]
            and refs["sourceTo"]["hash"] in candidate["fileHashes"]
        ):
            source_preload = candidate
    if source_preload is None:
        source_preload = read_norm_file(source_path, cwd, {"signal": signal, "maxLines": MAX_HASH_LINES, "store": store})
    dest_preload = read_norm_file(dest_path, cwd, {"signal": signal, "maxLines": MAX_HASH_LINES, "store": store})
    destination_edit, source_edit = _build_cross_edits(kind, refs, source_preload, dest_preload, source_path, dest_path)

    from ..fs_write import resolve_in_cwd
    from ..response import build_cross_move_response
    from tau.agent_core.agent_loop import AgentToolResult
    from tau.ai.types import TextContent

    dest_info = resolve_in_cwd(dest_path, cwd)
    dest_pipe = exec_pipeline(dest_path, destination_edit, cwd, {"signal": signal})
    if kind == "copy":
        # A copy never touches the source file, so it is a plain single-file commit.
        return commit_edit(
            dest_pipe, dest_info["absolute"], dest_info["resolved"],
            [destination_edit["remove_from"], destination_edit["remove_to"]], warnings, signal,
            verb="copied", noop_noun="Copy",
        )
    dest_result = commit_edit(
        dest_pipe, dest_info["absolute"], dest_info["resolved"],
        [destination_edit["remove_from"], destination_edit["remove_to"]], warnings, signal,
        verb="moved", noop_noun="Move",
    )
    src_pipe = exec_pipeline(source_path, source_edit, cwd, {"signal": signal})
    src_result = commit_edit(
        src_pipe, absolute, resolved, [source_edit["remove_from"], source_edit["remove_to"]], warnings, signal,
        verb="moved", noop_noun="Move",
    )
    src_span = src_pipe["spans"][0] if src_pipe.get("spans") else None
    moved_lines = (src_span["end"] - src_span["start"] + 1) if src_span else 0
    text, details = build_cross_move_response(
        src_pipe["path"], dest_pipe["path"], src_result.details, dest_result.details, moved_lines, warnings
    )
    return AgentToolResult(content=[TextContent(text=text)], details=details)


def _same_path(a, b):
    import os

    return os.path.realpath(a) == os.path.realpath(b)


def reg_copy(api, flags=None):
    return _make_execute("copy", flags or DEFAULT_EDIT_FLAGS)


def reg_move(api, flags=None):
    return _make_execute("move", flags or DEFAULT_EDIT_FLAGS)
