"""Port of src/batch.ts — group multiple same-file edits in one message into one commit.

When an assistant message issues two or more edit tool calls (replace / replace_match /
insert / copy / move) that resolve to the same file, they are planned together against a
single base snapshot, composed into one final content, written once, and recorded as one
undo with a combined diff. Non-last members return a placeholder; the last member commits.

Simplifications vs. the node build: cross-file moves are demoted out of batches (run
individually), and insert-pair merging / mid-batch abort bookkeeping are omitted.
"""

from __future__ import annotations

import threading
from typing import Optional

from .constants import MAX_RANGE_STALE_LINES
from .file_reader import read_norm_file, safe_snap_id
from .hashline.apply import plan_edit
from .hashline.hash import MAX_HASH_LINES, line_hashes
from .hashline.resolve import (
    res_edit,
    preserve_deletion_separators,
    RangeStaleError,
    AnchorMismatchError,
)
from .hashline.hasher import line_checksum
from .line_endings import join_separators, separators_for_spans, apply_span_endings
from .normalize import to_lf, strip_bom
from .paths import to_display_path
from .utils import (
    abort_if,
    is_rec,
    split_lines,
    splice_all,
    assert_line_limit,
    literal_escape_hints,
)
from .payload_contract import (
    norm_req,
    assert_req,
    assert_insert_req,
    assert_replace_match_req,
    assert_transfer_req,
)
from .config import read_config, get_diff_context_lines
from .edit_common import throw_if_strict_input, try_resolve_edit_target
from .fs_write import write_atomic, resolve_in_cwd
from .replace_diff import gen_diff, spans_from_hashes
from .served import serve_rows, served_hashes_from_diff
from .response import echo_block
from . import anchor_registry
from . import hash_store, pre_edit_snapshot
BATCHABLE_CALLS = {"replace", "insert", "replace_match", "copy", "move"}
MAX_TRACKED_BATCHES = 256


def _field(obj, name, default=None):
    """Read a field from a dict or an object (messages/blocks may be either)."""
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)

_lock = threading.RLock()
_plan: dict = {}       # tool_call_id -> member dict
_batches: dict = {}    # batch_key -> state dict
_next_key = 1
_planners: dict = {}   # kind -> planner fn


def register_batch_planner(kind: str, planner) -> None:
    _planners[kind] = planner


def batch_member_for(tool_call_id: str):
    with _lock:
        member = _plan.get(tool_call_id)
        if member is None or member["batch_key"] not in _batches:
            return None
        return member


def reset_batch_state_for_tests() -> None:
    with _lock:
        _plan.clear()
        _batches.clear()
        global _next_key
        _next_key = 1
        pre_edit_snapshot.clear_pre_edit_snapshots()


def _normalize_edit_args(name: str, args):
    if not is_rec(args):
        return None
    pair = "replace" if name == "replace_match" else ("remove" if name == "replace" else None)
    normalized = norm_req(args, pair)
    if not is_rec(normalized):
        return None
    path = normalized.get("path") if isinstance(normalized.get("path"), str) else None
    if name in ("copy", "move"):
        if not isinstance(normalized.get("source_from"), str):
            return None
        return {"kind": name, "source_from": normalized["source_from"], "path": path}
    if name == "replace_match":
        if not isinstance(normalized.get("replace_from"), str):
            return None
        return {"kind": "replace_match", "replace_from": normalized["replace_from"], "path": path}
    if isinstance(normalized.get("remove_from"), str):
        return {"kind": "replace", "remove_from": normalized["remove_from"], "path": path}
    if isinstance(normalized.get("anchor"), str):
        return {"kind": "insert", "anchor": normalized["anchor"], "path": path}
    return None


def _resolve_call_target(normalized, cwd: str):
    """Resolve the batch target file for a call; returns (target, source_target) or None."""
    kind = normalized["kind"]
    if kind in ("replace", "replace_match"):
        frm = normalized.get("remove_from") or normalized.get("replace_from")
        to = normalized.get("remove_to") or normalized.get("replace_to")
        target = try_resolve_edit_target(frm, to) or try_resolve_edit_target(frm)
        if target is not None:
            return target, None
        return None
    if kind == "insert":
        target = try_resolve_edit_target(normalized["anchor"])
        return (target, None) if target is not None else None
    # copy / move
    source_target = try_resolve_edit_target(normalized["source_from"])
    if source_target is None:
        return None
    return source_target, None


def plan_assistant_message(message, cwd: str) -> None:
    if _field(message, "role") != "assistant":
        return
    pre_edit_snapshot.clear_pre_edit_snapshots()
    content = _field(message, "content")
    if not isinstance(content, list):
        return
    calls = []
    for block in content:
        if _field(block, "type") != "toolCall":
            continue
        name = _field(block, "name")
        block_id = _field(block, "id")
        if name not in BATCHABLE_CALLS or not isinstance(block_id, str):
            continue
        calls.append({"id": block_id, "name": name, "args": _field(block, "arguments")})
    if len(calls) < 2:
        return

    resolved = []
    for call in calls:
        normalized = _normalize_edit_args(call["name"], call["args"])
        if normalized is None:
            continue
        # Demote cross-file moves out of batches.
        if call["name"] == "move":
            source_target = try_resolve_edit_target(normalized["source_from"])
            anchor = normalized.get("anchor")
            dest_target = try_resolve_edit_target(anchor) if isinstance(anchor, str) else None
            if source_target is None:
                continue
            import os

            if dest_target is not None and os.path.realpath(source_target) != os.path.realpath(dest_target):
                continue  # cross-file move: run individually
            resolved.append({"id": call["id"], "target": source_target, "kind": call["name"], "args": call["args"]})
            continue
        target, _ = _resolve_call_target(normalized, cwd)
        if target is None:
            continue
        resolved.append({"id": call["id"], "target": target, "kind": call["name"], "args": call["args"]})

    groups = {}
    for item in resolved:
        groups.setdefault(item["target"], []).append(item)
    final_groups = [g for g in groups.values() if len(g) >= 2]

    with _lock:
        global _next_key
        for state in _batches.values():
            state["stale"] = True
        for group in final_groups:
            key = _next_key
            _next_key += 1
            _batches[key] = {
                "display": len([b for b in _batches.values() if not b.get("stale")]) + 1,
                "target": group[0]["target"],
                "member_ids": [item["id"] for item in group],
                "stale": False,
                "base": None,
                "paths": None,
                "served": None,
                "pieces": [],
                "applied": 0,
                "noops": 0,
                "failed": False,
                "warnings": [],
            }
            for index, item in enumerate(group):
                _plan[item["id"]] = {
                    "batch_key": key,
                    "id": item["id"],
                    "display": _batches[key]["display"],
                    "total": len(final_groups),
                    "target": item["target"],
                    "kind": item["kind"],
                    "args": item["args"],
                    "order": index + 1,
                    "size": len(group),
                    "last": index == len(group) - 1,
                }
        # cap
        while len(_batches) > MAX_TRACKED_BATCHES:
            oldest = next(iter(_batches))
            state = _batches.pop(oldest)
            for member_id in state["member_ids"]:
                _plan.pop(member_id, None)


def _ensure_base(member, target_path, mutation_target_path, cwd, signal):
    with _lock:
        state = _batches.get(member["batch_key"])
    if state is None:
        raise ValueError(f"[E_STALE_ANCHOR] Batch {member['display']} is no longer tracked. Call read for fresh anchors.")
    if state.get("base") is not None:
        return state["base"]
    abort_if(signal)
    store = hash_store.load_hash_store()
    file = read_norm_file(target_path, cwd, {"signal": signal, "maxLines": MAX_HASH_LINES, "store": store})
    base = {
        "content": file["normalized"],
        "hashes": list(file["fileHashes"]),
        "bom": file["bom"],
        "ending": file["originalEnding"],
        "separators": file["endingSeparators"],
        "identity": file["identity"],
        "hadUtf8DecodeErrors": file.get("hadUtf8DecodeErrors"),
        "absolutePath": file["absolutePath"],
        "baseLines": split_lines(file["normalized"]),
    }
    served = anchor_registry.served_for_path(file["absolutePath"])
    with _lock:
        state["base"] = base
        state["served"] = dict(served) if served else None
        state["paths"] = {
            "absolutePath": file["absolutePath"],
            "mutationTargetPath": mutation_target_path,
            "displayPath": to_display_path(cwd, file["absolutePath"], target_path),
        }
    return base


def _compose(base_content: str, pieces) -> str:
    lines = split_lines(base_content)
    for piece in sorted(pieces, key=lambda p: p["start"], reverse=True):
        splice_all(lines, piece["start"] - 1, piece["end"] - piece["start"] + 1, piece["new_lines"])
    composed = "\n".join(lines)
    if lines and (base_content.endswith("\n") or lines[-1] == ""):
        composed += "\n"
    return composed


def _piece_spans(pieces):
    spans = []
    for piece in sorted(pieces, key=lambda p: p["start"]):
        spans.append({"start": piece["start"] - 1, "end": piece["end"] - 1, "replacementCount": len(piece["new_lines"])})
    return spans


def finish_batch(member, signal) -> None:
    from tau.agent_core.agent_loop import AgentToolResult
    from tau.ai.types import TextContent

    with _lock:
        state = _batches.get(member["batch_key"])
    if state is None or state.get("base") is None or state.get("paths") is None:
        raise ValueError(f"[E_STALE_ANCHOR] Batch {member['display']} is no longer tracked. Call read for fresh anchors.")
    if state.get("failed"):
        raise ValueError(f"[E_OP_ABORTED] Batch {state['display']} aborted.")
    base = state["base"]
    paths = state["paths"]
    pieces = state["pieces"]

    # Overlap check.
    ordered = sorted(pieces, key=lambda p: p["start"])
    for i in range(1, len(ordered)):
        prev, current = ordered[i - 1], ordered[i]
        if current["start"] <= prev["end"]:
            _discard(state)
            raise ValueError(
                f"[E_BATCH_OVERLAP] Batch {state['display']} has overlapping ranges "
                f"(lines {prev['start']}-{prev['end']} and {current['start']}-{current['end']})."
            )

    composed = _compose(base["content"], pieces)
    warnings = list(state["warnings"])
    if base["hadUtf8DecodeErrors"]:
        warnings.append("Non-UTF-8 bytes were shown as U+FFFD; this edit rewrote the file as UTF-8.")

    from .utils import assert_byte_limit

    spans = _piece_spans(pieces) if composed else [{"start": 0, "end": max(0, len(base["hashes"]) - 1), "replacementCount": 1}]
    result_separators = separators_for_spans(base["separators"], len(base["hashes"]), spans, composed, base["ending"], base["baseLines"])
    apply_span_endings(result_separators, [{"start": p["start"] - 1, "end": p["end"] - 1, "replacementCount": len(p["new_lines"])} for p in pieces])
    final_bytes = base["bom"] + join_separators(composed, result_separators)

    try:
        throw_if_strict_input(warnings)
        assert_line_limit(composed, paths["displayPath"], MAX_HASH_LINES)
        assert_byte_limit(final_bytes, paths["displayPath"])
    except Exception as error:
        _discard(state)
        raise

    # Lost-update guard: the file must still match the base.
    try:
        with open(paths["absolutePath"], "r", encoding="utf-8") as f:
            current_raw = f.read()
    except FileNotFoundError:
        _discard(state)
        raise ValueError(f"[E_OP_ABORTED] Batch {state['display']} aborted: the file was deleted after the batch started.")
    if to_lf(strip_bom(current_raw)[1]) != base["content"]:
        _discard(state)
        raise ValueError(f"[E_OP_ABORTED] Batch {state['display']} aborted: the file changed after the batch started. Call read for fresh anchors and retry.")

    store = hash_store.load_hash_store()
    # Single undo for the whole batch.
    hash_store.upsert_undo(store, paths["mutationTargetPath"], {
        "content": base["content"],
        "bom": base["bom"],
        "ending": base["ending"],
        "hashes": base["hashes"],
        "resultContent": composed,
        **({"resultSeparators": result_separators} if result_separators else {}),
    })
    write_atomic(paths["absolutePath"], final_bytes, base["identity"])

    # Finalize result anchors + combined diff.
    result_hashes = line_hashes(composed, paths["absolutePath"], previous={"content": base["content"], "hashes": base["hashes"], "spans": spans}, store=store)
    diff_result = gen_diff(base["content"], composed, get_diff_context_lines(), result_hashes, base["hashes"], None, spans)
    line_numbers = list(diff_result["lineNumbers"])
    diff = diff_result["diff"]
    echoed_diff = diff  # before the TUI-only header is prepended
    # The TUI splits this header off the diff and colors it as a warning.
    if diff:
        diff = f"batch {member['display']}:\n{diff}"
        line_numbers.insert(0, None)
    wanted = served_hashes_from_diff(diff)
    serve_rows(paths["mutationTargetPath"], result_hashes, split_lines(composed), wanted)

    reclaim = anchor_registry.format_anchor_reclaim_notice(anchor_registry.take_reclaimed_paths())
    if reclaim:
        warnings.append(reclaim)

    _discard(state)
    header = f"[batch {member['display']}: {member['size']} edit(s) applied as one]"
    echoed = echo_block(echoed_diff)
    parts = [header]
    if echoed:
        parts.append(echoed.strip("\n"))
    if warnings:
        parts.append("\n".join(warnings))
    return AgentToolResult(
        content=[TextContent(text="\n\n".join(parts))],
        details={
            "diff": diff,
            "diffLineNumbers": line_numbers,
            "warnings": warnings or None,
            "batch": {"size": member["size"], "last": True},
        },
    )


def _discard(state) -> None:
    with _lock:
        key = None
        for b_key, b_state in _batches.items():
            if b_state is state:
                key = b_key
                break
        if key is not None:
            for member_id in state["member_ids"]:
                _plan.pop(member_id, None)
            _batches.pop(key, None)


def execute_batch_member(member, target_path, mutation_target_path, cwd, signal):
    from tau.agent_core.agent_loop import AgentToolResult
    from tau.ai.types import TextContent

    with _lock:
        state = _batches.get(member["batch_key"])
    if state is None:
        raise ValueError(f"[E_STALE_ANCHOR] Batch {member['display']} is no longer tracked. Call read for fresh anchors.")
    if state.get("failed"):
        raise ValueError(f"[E_OP_ABORTED] Batch {state['display']} aborted.")
    base = _ensure_base(member, target_path, mutation_target_path, cwd, signal)

    planner = _planners.get(member["kind"])
    if planner is None:
        _note_failure(state)
        raise ValueError(f"[E_OP_ABORTED] No batch planner for {member['kind']}.")
    member_plan = planner({"member": member, "base": base, "displayPath": (state.get("paths") or {}).get("displayPath", target_path), "served": state.get("served"), "cwd": cwd, "signal": signal})
    if member_plan is None:
        _note_failure(state)
        raise ValueError(f"[E_OP_ABORTED] Batch member {member['order']} produced no plan.")

    hedit = member_plan["hedit"]
    effective = preserve_deletion_separators(hedit, base["baseLines"], base["hashes"])
    try:
        planned = plan_edit(base["content"], effective, base["hashes"], {"filePath": (state.get("paths") or {}).get("displayPath", target_path), "servedHashes": state.get("served"), "signal": signal, "baseFileLines": base["baseLines"]})
    except (RangeStaleError, AnchorMismatchError):
        _note_failure(state)
        raise
    except Exception:
        _note_failure(state)
        raise

    start = planned["resolved"]["hash_bounds"][0]["line"]
    end = planned["resolved"]["hash_bounds"][1]["line"]
    new_lines = planned["resolved"]["content_lines"]
    original_slice = base["baseLines"][start - 1 : end]
    noop = len(original_slice) == len(new_lines) and all(original_slice[i] == new_lines[i] for i in range(len(original_slice)))

    piece = {"order": member["order"], "kind": member["kind"], "start": start, "end": end, "new_lines": list(new_lines), "warnings": list(member_plan.get("warnings", [])) + list(planned.get("warnings", [])), "noop": noop}
    with _lock:
        state["pieces"].append(piece)
        if noop:
            state["noops"] += 1
        else:
            state["applied"] += 1
        state["warnings"].extend(piece["warnings"])

    if not member["last"]:
        return AgentToolResult(
            content=[TextContent(text=f"[batch {member['display']}] edit {member['order']}/{member['size']} queued.")],
            details={"batch": {"id": member["id"], "size": member["size"], "last": False}},
        )
    return finish_batch(member, signal)


def _note_failure(state) -> None:
    with _lock:
        state["failed"] = True


def note_batch_failure(member, error) -> None:
    with _lock:
        state = _batches.get(member["batch_key"])
    if state is not None:
        state["failed"] = True


def finalize_turn(tool_call_ids) -> None:
    """Drop batch plans for tool calls that completed this turn (node: finalizeTurn).

    Batches are normally discarded when their last member commits (``_discard``); this is
    the safety net for batches that were planned but never finished — e.g. a member errored
    or was never called — so stale plan/state entries do not accumulate across turns.
    """
    with _lock:
        keys = set()
        for tid in tool_call_ids:
            member = _plan.get(tid)
            if member:
                keys.add(member["batch_key"])
        for key in keys:
            state = _batches.pop(key, None)
            if state:
                for member_id in state["member_ids"]:
                    _plan.pop(member_id, None)
    pre_edit_snapshot.clear_pre_edit_snapshots()


# -- batch member planners (build each member's HEdit against the shared base) -------


def _plan_replace(inp):
    args = norm_req(inp["member"]["args"], "remove")
    warnings = literal_escape_hints([args["text"]], "text")
    hedit = res_edit({"remove_from": args["remove_from"], "remove_to": args["remove_to"], "text": args["text"]}, [])
    return {"hedit": hedit, "warnings": warnings, "foldedLines": 0}


def _plan_replace_match(inp):
    from .tools.replace_match import build_replace_match_edit, _parse_match_anchors

    req = norm_req(inp["member"]["args"], "replace")
    assert_replace_match_req(req)
    refs, warnings = _parse_match_anchors(req)
    base = inp["base"]
    preload = {"normalized": base["content"], "fileHashes": base["hashes"]}
    plan = build_replace_match_edit(req, refs, preload, inp["displayPath"])
    hedit = res_edit(plan["editParams"], [])
    return {"hedit": hedit, "warnings": warnings, "foldedLines": 0}


def _plan_insert(inp):
    from .hashline.parse import parse_hash_ref, parse_payload_text
    from .hashline.resolve import resolve_anchor_line, strip_anchor_row

    args = norm_req(inp["member"]["args"])
    base = inp["base"]
    file_lines = split_lines(base["content"])
    ref = parse_hash_ref(strip_anchor_row(args["anchor"].strip(), "anchor entry"))
    line = resolve_anchor_line(ref, file_lines, base["hashes"], inp["displayPath"])
    anchor_line = file_lines[line - 1] if base["content"] else None
    parsed = parse_payload_text("\n" if not args["text"] else args["text"])
    if anchor_line is None:
        edit_text = list(parsed["lines"])
    elif args["direction"] == "after":
        edit_text = [anchor_line, *parsed["lines"]]
    else:
        edit_text = [*parsed["lines"], anchor_line]
    hedit = res_edit({"remove_from": ref["hash"], "remove_to": ref["hash"], "text": edit_text}, [])
    return {"hedit": hedit, "warnings": [], "foldedLines": 1, "direction": args["direction"]}


def _plan_transfer(inp):
    from .tools.copy_move import _build_single_file_edit, _parse_transfer_anchors

    kind = inp["member"]["kind"]
    args = norm_req(inp["member"]["args"])
    refs, warnings = _parse_transfer_anchors(args)
    base = inp["base"]
    preload = {"normalized": base["content"], "fileHashes": base["hashes"]}
    edit = _build_single_file_edit(kind, refs, preload, inp["displayPath"])
    hedit = res_edit(edit, [])
    return {"hedit": hedit, "warnings": warnings, "foldedLines": 1 if kind == "copy" else 0}


def register_default_planners() -> None:
    register_batch_planner("replace", _plan_replace)
    register_batch_planner("replace_match", _plan_replace_match)
    register_batch_planner("insert", _plan_insert)
    register_batch_planner("copy", _plan_transfer)
    register_batch_planner("move", _plan_transfer)
