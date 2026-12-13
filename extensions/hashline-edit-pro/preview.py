"""Call-line previews (port of the reference's compPreview and its siblings).

The TUI runs these while a tool call's arguments are still streaming in, so the user
sees the diff an edit would produce before it commits. They run the same pipeline as
the tool but never write: the file is read with ``noPersist`` and the result allocation
is not stored, so a preview leaves no trace in the anchor registry or the hash store.
"""

from __future__ import annotations

from .hashline.hash import MAX_HASH_LINES
from .file_reader import read_norm_file
from .hashline.parse import parse_hash_ref
from .hashline.resolve import resolve_anchor_line, strip_anchor_row
from .hashline.parse import parse_payload_text
from .payload_contract import (
    assert_replace_match_req,
    assert_req,
    assert_transfer_req,
    norm_req,
)
from .paths import to_cwd
from .utils import split_lines
from . import anchor_registry
from . import hash_store
from .replace_diff import gen_diff
from .tools.replace import exec_pipeline

# The reference previews with more context than a committed diff carries.
PREVIEW_CONTEXT_LINES = 4


def _pipe_preview(pipe) -> dict:
    if pipe["originalNormalized"] == pipe["result"]:
        return {"diff": "", "path": pipe["path"]}
    diff_result = gen_diff(
        pipe["originalNormalized"],
        pipe["result"],
        PREVIEW_CONTEXT_LINES,
        pipe["resultHashes"],
        pipe["originalHashes"],
        None,
        pipe.get("spans"),
    )
    return {"diff": diff_result["diff"], "path": pipe["path"]}


def _failure(error) -> dict:
    return {"error": str(error)}


def _preload(target_path, cwd, signal):
    return read_norm_file(
        target_path,
        cwd,
        {"signal": signal, "maxLines": MAX_HASH_LINES, "store": hash_store.load_hash_store(), "noPersist": True},
    )


def replace_preview(params, cwd, signal=None) -> dict:
    try:
        canonical = norm_req(params, "remove")
        assert_req(canonical)
        target = _target_for(
            canonical.get("remove_from"),
            canonical.get("remove_to"),
            canonical.get("path"),
            cwd,
        )
        return _pipe_preview(exec_pipeline(target, canonical, cwd, {"signal": signal, "noPersist": True}))
    except Exception as error:  # a preview may fail for any reason; show it inline
        return _failure(error)


def replace_match_preview(params, cwd, signal=None) -> dict:
    try:
        from .tools.replace_match import _parse_match_anchors, build_replace_match_edit

        canonical = norm_req(params, "replace")
        assert_replace_match_req(canonical)
        refs, _warnings = _parse_match_anchors(canonical)
        target = _target_for(
            canonical.get("replace_from"),
            canonical.get("replace_to"),
            canonical.get("path"),
            cwd,
        )
        norm = _preload(target, cwd, signal)
        plan = build_replace_match_edit(canonical, refs, norm, target)
        return _pipe_preview(exec_pipeline(target, plan["editParams"], cwd, {"signal": signal, "noPersist": True}))
    except Exception as error:
        return _failure(error)


def insert_preview(params, cwd, signal=None) -> dict:
    try:
        from .payload_contract import assert_insert_req

        canonical = norm_req(params)
        assert_insert_req(canonical)
        anchor = canonical["anchor"]
        owner = anchor_registry.owner_of(parse_hash_ref(strip_anchor_row(anchor.strip(), "anchor entry"))["hash"])
        target = canonical.get("path") or (owner["path"] if owner else None)
        if target is None:
            raise ValueError("[E_STALE_ANCHOR] The anchor was not served in this session. Call read() first.")
        norm = _preload(target, cwd, signal)
        file_lines = split_lines(norm["normalized"])
        ref = parse_hash_ref(strip_anchor_row(anchor.strip(), "anchor entry"))
        line = resolve_anchor_line(ref, file_lines, norm["fileHashes"], norm["absolutePath"])
        anchor_line = file_lines[line - 1] if norm["normalized"] else None
        parsed = parse_payload_text("\n" if not canonical["text"] else canonical["text"])
        if anchor_line is None:
            edit_text = list(parsed["lines"])
        elif canonical["direction"] == "after":
            edit_text = [anchor_line, *parsed["lines"]]
        else:
            edit_text = [*parsed["lines"], anchor_line]
        return _pipe_preview(
            exec_pipeline(
                target,
                {"remove_from": ref["hash"], "remove_to": ref["hash"], "text": edit_text},
                cwd,
                {"signal": signal, "noPersist": True},
            )
        )
    except Exception as error:
        return _failure(error)

def _transfer_preview(kind, params, cwd, signal=None) -> dict:
    """Preview a copy/move. Cross-file transfers show the destination change."""
    try:
        from .tools.copy_move import (
            _build_cross_edits,
            _build_single_file_edit,
            _parse_transfer_anchors,
            _same_path,
        )
        from .edit_common import resolve_edit_target
        from .paths import to_display_path

        canonical = norm_req(params)
        assert_transfer_req(canonical)
        refs, _warnings = _parse_transfer_anchors(canonical)
        source = resolve_edit_target(canonical["source_from"], canonical["source_to"])
        destination = resolve_edit_target(canonical["anchor"])
        if _same_path(source, destination):
            norm = _preload(source, cwd, signal)
            edit = _build_single_file_edit(kind, refs, norm, source)
            return _pipe_preview(exec_pipeline(source, edit, cwd, {"signal": signal, "noPersist": True}))

        source_norm = _preload(source, cwd, signal)
        dest_norm = _preload(destination, cwd, signal)
        source_display = to_display_path(cwd, source)
        dest_display = to_display_path(cwd, destination)
        destination_edit, _source_edit = _build_cross_edits(
            kind, refs, source_norm, dest_norm, source_display, dest_display
        )
        return _pipe_preview(
            exec_pipeline(destination, destination_edit, cwd, {"signal": signal, "noPersist": True})
        )
    except Exception as error:
        return _failure(error)


def copy_preview(params, cwd, signal=None) -> dict:
    return _transfer_preview("copy", params, cwd, signal)


def move_preview(params, cwd, signal=None) -> dict:
    return _transfer_preview("move", params, cwd, signal)


def _target_for(remove_from, remove_to, provided_path, cwd):
    from .edit_common import resolve_edit_target_with_requirement

    return resolve_edit_target_with_requirement(
        remove_from=remove_from,
        remove_to=remove_to,
        provided_path=provided_path,
        cwd=cwd,
    )


# Tool name -> preview function, attached to the tool definitions in index.py.
PREVIEWS = {
    "replace": replace_preview,
    "replace_match": replace_match_preview,
    "insert": insert_preview,
    "copy": copy_preview,
    "move": move_preview,
}