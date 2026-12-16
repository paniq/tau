"""Port of src/replace-undo.ts — undo_last_change (restore the previous edit)."""

from __future__ import annotations

import os

from ..normalize import to_lf, strip_bom, restore_endings
from ..line_endings import join_separators
from ..paths import to_cwd
from ..utils import make_prepare_arguments, split_lines, cnt_diff
from ..hashline.hash import line_hashes
from ..hashline.hasher import line_checksum
from ..hashline.apply import changed_range
from ..replace_diff import gen_diff, gen_patch, spans_from_hashes
from ..response import build_metrics, echo_block
from ..prompts import load_p, load_guidelines
from ..edit_common import with_undo_prompts, DEFAULT_EDIT_FLAGS
from ..config import get_diff_context_lines
from ..fs_write import write_atomic, resolve_in_cwd
from .. import anchor_registry
from .. import hash_store
from ..served import serve_rows, served_hashes_from_diff

R_DESC = load_p("../tool-prompts/undo-last-change.md")
R_SNIPPET = load_p("../tool-prompts/undo-last-change-snippet.md")


def _undo_guide():
    return load_guidelines("../tool-prompts/undo-last-change-guidelines.md")


UNDO_SCHEMA = {
    "type": "object",
    "properties": {"path": {"type": "string", "description": "Path to the file to undo"}},
    "required": ["path"],
}


def get_undo(path: str):
    store = hash_store.load_hash_store()
    record = hash_store.get_undo_entry(store, path)
    if not record:
        return None
    ending = record["ending"]
    if ending not in ("\r\n", "\n", "\r"):
        hash_store.delete_undo(store, path)
        return None
    return record


def clear_undo(path: str) -> None:
    try:
        hash_store.delete_undo(hash_store.load_hash_store(), path)
    except Exception:
        pass


def reg_undo(api, flags=None):
    flags = flags or DEFAULT_EDIT_FLAGS
    prompted = with_undo_prompts({"description": R_DESC, "snippet": R_SNIPPET, "guidelines": _undo_guide()}, flags)

    def execute(tool_call_id, params, signal=None, on_update=None, ctx=None):
        from tau.agent_core.agent_loop import AgentToolResult
        from tau.ai.types import TextContent

        cwd = (ctx or {}).get("cwd") if isinstance(ctx, dict) else getattr(ctx, "cwd", None)
        path = params.get("path")
        if not isinstance(path, str) or not path:
            raise ValueError('[E_BAD_SHAPE] Undo request requires a non-empty "path" string.')
        resolved = resolve_in_cwd(path, cwd)["resolved"]

        undo = get_undo(resolved)
        if not undo:
            if not os.path.exists(resolved):
                raise ValueError(f"[E_NOT_FOUND] File not found: {path}. Nothing was reverted.")
            raise ValueError(f"[E_UNDO_NONE] No undo history for {path}.")

        current_raw = None
        try:
            with open(resolved, "r", encoding="utf-8") as f:
                current_raw = f.read()
        except FileNotFoundError:
            current_raw = None
        except OSError:
            current_raw = None

        # The on-disk file must still match what the edit produced, else refuse.
        expected_result = undo["bom"] + (
            join_separators(undo["resultContent"], undo["resultSeparators"])
            if undo.get("resultSeparators")
            else restore_endings(undo["resultContent"], undo["ending"])
        )
        if current_raw is not None and current_raw != expected_result:
            raise ValueError(
                f"[E_UNDO_STALE] Cannot undo last change on {path}: the file was modified after the edit, "
                "so nothing was reverted and the file was left untouched. The undo record is kept. "
                "Do not edit the file to force the undo. Call read() to inspect the current state."
            )

        restored_bytes = undo["bom"] + (
            join_separators(undo["content"], undo["separators"])
            if undo.get("separators")
            else restore_endings(undo["content"], undo["ending"])
        )
        write_atomic(resolved, restored_bytes)

        current_normalized = "" if current_raw is None else to_lf(strip_bom(current_raw)[1])
        current_hashes = line_hashes(current_normalized, resolved)
        # What the undone edit had changed, so the summary can say how many lines went away.
        replaced = gen_diff(undo["content"], undo["resultContent"], 0, None, undo["hashes"], {"unlimited": True})
        lines_added = cnt_diff(replaced["diff"], "+")
        lines_removed = cnt_diff(replaced["diff"], "-")
        undo_spans = spans_from_hashes(current_hashes, undo["hashes"])
        diff_result = gen_diff(
            current_normalized,
            undo["content"],
            get_diff_context_lines(),
            undo["hashes"],
            current_hashes,
            None,
            undo_spans,
        )
        undo_diff = diff_result["diff"]

        # Restore the anchor snapshot + claims to the pre-edit state.
        store = hash_store.load_hash_store()
        undo_lines = split_lines(undo["content"])
        try:
            hash_store.persist_snapshot(store, resolved, undo["content"], undo["hashes"], [line_checksum(l) for l in undo_lines])
            anchor_registry.free_anchors(resolved)
            anchor_registry.adopt_anchors(resolved, [(undo["hashes"][i], line_checksum(undo_lines[i])) for i in range(len(undo_lines))])
            serve_rows(resolved, undo["hashes"], undo_lines, served_hashes_from_diff(undo_diff))
        except Exception:
            pass
        clear_undo(resolved)

        parts = [f"Undone last change on {path}."]
        if current_raw is None:
            parts.append("The file was deleted; restored it from undo history.")
        if lines_added > 0 or lines_removed > 0:
            parts.append(f"Removed {lines_added} line(s), restored {lines_removed} line(s).")
        echoed = echo_block(undo_diff)
        if echoed:
            parts.append("\n" + echoed.strip("\n") + "\n")
        parts.append("Call read for fresh anchors.")
        reclaim = anchor_registry.format_anchor_reclaim_notice(anchor_registry.take_reclaimed_paths())
        if reclaim:
            parts.append(reclaim)
        restored = changed_range(current_normalized, undo["content"])
        patch_result = gen_patch(path, current_normalized, undo["content"])
        details = {
            "diff": undo_diff,
            "diffLineNumbers": [line if line is not None else None for line in diff_result["lineNumbers"]],
            "patch": patch_result["patch"],
            "metrics": build_metrics(
                "applied",
                1,
                0,
                1 if reclaim else 0,
                restored["firstChangedLine"] if restored else None,
                restored["lastChangedLine"] if restored else None,
                added_lines=lines_removed,
                removed_lines=lines_added,
            ),
        }
        if patch_result["truncated"]:
            details["patchTruncated"] = True
        return AgentToolResult(content=[TextContent(text="\n".join(parts))], details=details)

    return {
        "name": "undo_last_change",
        "label": "Undo Last Change",
        "description": prompted["description"],
        "promptSnippet": prompted["snippet"],
        "promptGuidelines": prompted["guidelines"],
        "prepareArguments": make_prepare_arguments(),
        "parameters": UNDO_SCHEMA,
        "executionMode": "sequential",
        "execute": execute,
    }
