"""Port of src/edit-common.ts — shared helpers for the hashline edit tools.

Includes anchor->file resolution, the optional-path requirement, strict-input gating, a
per-path mutation queue, and the prompt builders that shape each tool's model-facing
description/snippet/guidelines.
"""

from __future__ import annotations

import threading
from typing import Optional

from .fs_write import resolve_in_cwd
from .utils import abort_if, make_prepare_arguments
from .hashline.parse import parse_hash_ref
from .hashline.resolve import strip_anchor_row, AnchorMismatchError, RangeStaleError
from . import anchor_registry
from .config import read_config
from .prompts import load_guidelines  # noqa: F401  (re-exported for tool modules)

edit_prepare = make_prepare_arguments()


DEFAULT_EDIT_FLAGS = {
    "requirePath": False,
    "strictInput": False,
    "autoRead": True,
    "autoReadAllActive": False,
    "autoReadAllOutline": False,
    "replaceMatchEnabled": True,
    "copyMoveEnabled": True,
    "codemode": False,
}


def edit_tool_enabled(tool: str, flags: dict) -> bool:
    if tool == "replace_match":
        return flags.get("replaceMatchEnabled", True)
    if tool in ("copy", "move"):
        return flags.get("copyMoveEnabled", True)
    return True


def current_edit_flags(codemode: bool = False) -> dict:
    config = read_config()
    return {
        "requirePath": config.get("requirePath") is True,
        "strictInput": config.get("strictInput") is True,
        "autoRead": config.get("autoRead") is not False,
        "autoReadAllActive": (config.get("autoReadAll") or "off") != "off",
        "autoReadAllOutline": (config.get("autoReadAll") or "off") == "outline",
        "replaceMatchEnabled": config.get("replaceMatchEnabled") is not False,
        "copyMoveEnabled": config.get("copyMoveEnabled") is not False,
        "codemode": codemode,
    }


def stale_anchor_message(hash_value: str, next_text: str = "Call read() on the target file for fresh anchors.") -> str:
    if anchor_registry.owner_of(hash_value) is not None:
        state = "is stale: it was valid earlier in this session, but its line was edited or its anchors were freed since."
    else:
        state = "is not a live anchor in this session: it was either never served, or a write freed it since."
    return f'[E_STALE_ANCHOR] "{hash_value}" {state} {next_text}'


def resolve_edit_target(remove_from: str, remove_to: Optional[str] = None) -> str:
    refs = [r for r in (remove_from, remove_to) if isinstance(r, str)]
    hashes = [parse_hash_ref(strip_anchor_row(ref.strip(), "anchor entry"))["hash"] for ref in refs]
    owners = [anchor_registry.owner_of(h) for h in hashes]
    for i, owner in enumerate(owners):
        if not owner:
            raise ValueError(stale_anchor_message(hashes[i]))
    paths = {owner["path"] for owner in owners}
    if len(paths) > 1:
        raise ValueError(
            f"[E_BAD_SHAPE] The anchors are owned by different files ({', '.join(o['path'] for o in owners)}); "
            "edit one file per call."
        )
    return owners[0]["path"]


def try_resolve_edit_target(remove_from, remove_to=None):
    if not isinstance(remove_from, str):
        return None
    try:
        return resolve_edit_target(remove_from, remove_to)
    except Exception:
        return None


def assert_path_option(provided_path, cwd: str, targets, expected: str, request_label: str) -> None:
    require_path = read_config().get("requirePath") is True
    if provided_path is None or (require_path and provided_path == ""):
        if require_path:
            raise ValueError(
                f"[E_BAD_SHAPE] {request_label} requires a non-empty \"path\" string when require-path mode is on. "
                f"Provide `path` matching {expected}."
            )
        return
    if not isinstance(provided_path, str) or not provided_path:
        raise ValueError(f"[E_BAD_SHAPE] {request_label} field \"path\" must be a non-empty string when provided.")
    resolved = resolve_in_cwd(provided_path, cwd)["resolved"]
    if resolved not in targets:
        raise ValueError(f"[E_BAD_SHAPE] Provided \"path\" \"{provided_path}\" does not match {expected}.")


def resolve_edit_target_with_requirement(remove_from=None, remove_to=None, anchor=None, provided_path=None, cwd=None, anchor_target=None) -> str:
    if anchor_target is None:
        anchor_target = resolve_edit_target(anchor) if isinstance(anchor, str) else resolve_edit_target(remove_from, remove_to)
    assert_path_option(provided_path, cwd, [anchor_target], f'anchor ownership "{anchor_target}"', "Edit request")
    return anchor_target


_STRICT_INPUT_REJECT_CODES = ("[W_BAD_SHAPE]", "[W_BAD_REF]", "[W_INVALID_PATCH]", "[W_BARE_HASH_PREFIX]", "[W_ANCHOR_CASE]")


def throw_if_strict_input(warnings) -> None:
    fixes = [w for w in warnings if any(w.startswith(code) for code in _STRICT_INPUT_REJECT_CODES)]
    if not fixes:
        return
    if read_config().get("strictInput") is True:
        raise ValueError(
            "[E_BAD_SHAPE] Strict-input mode rejects auto-fixable input and replace_match retyping warnings:\n"
            + "\n".join(fixes)
        )


# -- per-path mutation queue (serializes mutations to the same file) ----------------

_mutation_locks = {}
_mutation_guard = threading.Lock()


class _MutationQueue:
    def run(self, resolved_path: str, fn):
        with _mutation_guard:
            lock = _mutation_locks.setdefault(resolved_path, threading.Lock())
        with lock:
            return fn()


_mutation_queue = _MutationQueue()


def _adopt_error_anchors(resolved: str, error) -> None:
    """Register the anchors an edit error printed, so the caller can retry with them."""
    feedback = getattr(error, "feedback_map", None) or getattr(error, "range_served_map", None)
    if feedback:
        anchor_registry.adopt_anchors(resolved, list(feedback.items()))


def queued_edit(path: str, cwd: str, signal, work):
    abort_if(signal)
    result = resolve_in_cwd(path, cwd)
    absolute, resolved = result["absolute"], result["resolved"]

    def inner():
        abort_if(signal)
        try:
            return work(absolute, resolved)
        except (AnchorMismatchError, RangeStaleError) as error:
            # The error text prints the range with fresh anchors and tells the caller to retry
            # with them; register those anchors so that retry works instead of looping.
            _adopt_error_anchors(resolved, error)
            raise

    return _mutation_queue.run(resolved, inner)


# -- prompt builders -----------------------------------------------------------------

def _join_ops(ops, backtick: bool = False, separator: str = ","):
    formatted = [f"`{op}`" if backtick else op for op in ops]
    if separator == "/":
        return "/".join(formatted)
    if len(formatted) <= 1:
        return formatted[0] if formatted else ""
    last = formatted[-1]
    head = ", ".join(formatted[:-1])
    if len(formatted) == 2:
        return f"{head} or {last}"
    return f"{head}, or {last}"


def _gated_ops(ops, flags):
    return [op for op in ops if edit_tool_enabled(op, flags)]


_SHARED_EDIT_OPS = ["replace", "replace_match", "insert", "copy", "move"]
_SHARED_DIFF_OPS = ["replace", "replace_match", "insert", "copy", "move", "undo_last_change"]


def _path_guideline(flags) -> str:
    tools = _join_ops(_gated_ops(_SHARED_EDIT_OPS, flags), backtick=True)
    if flags.get("requirePath"):
        return f"{tools}: pass `path` matching the file the anchors were served for; it is required and must match anchor ownership."
    return f"{tools}: anchors resolve the file; `path` is optional but must match anchor ownership when passed."


def _diff_guideline(flags) -> str:
    tools = _join_ops(_gated_ops(_SHARED_DIFF_OPS, flags), backtick=True)
    return (
        f"{tools}: each result echoes the range it changed as an anchored diff. `-anchor│` rows are dead anchors; "
        "`+anchor│` and ` anchor│` rows carry live anchors for the next edit. Rows the echo does not show keep "
        "their anchors, so a follow-up edit on them needs no re-read."
    )


def _payload_guideline(flags) -> str:
    tools = _join_ops(_gated_ops(["replace", "replace_match", "insert"], flags), backtick=True)
    return (
        f"{tools}: `text` is written exactly as received; escapes are decoded once when the call is parsed, and the "
        "tool never decodes again — `\\uXXXX` is the character, `\\\\uXXXX` the literal text."
    )


def _preference_guideline(flags) -> str:
    tools = _gated_ops(["read", "replace", "replace_match", "insert", "copy", "move", "grep", "undo_last_change"], flags)
    return f"Remember to use the hashline tools for every file read and edit: {_join_ops(tools, backtick=True)}."


def with_read_prompts(base: dict, flags: dict) -> dict:
    preference = _preference_guideline(flags)
    guidelines = [g["text"] for g in base.get("guidelines", [])]
    return {
        "description": base["description"],
        "snippet": base["snippet"],
        "guidelines": [preference, *guidelines],
    }


def with_replace_prompts(base: dict, flags: dict) -> dict:
    shared = [_path_guideline(flags)]
    if flags.get("autoRead"):
        shared.append(_diff_guideline(flags))
    shared.append(_payload_guideline(flags))
    guidelines = [g["text"] for g in base.get("guidelines", [])]
    return {
        "description": base["description"],
        "snippet": base["snippet"],
        "guidelines": [*guidelines, *shared],
    }


def with_insert_prompts(base: dict, flags: dict) -> dict:
    return {
        "description": base["description"],
        "snippet": base["snippet"],
        "guidelines": [g["text"] for g in base.get("guidelines", [])],
    }


def with_replace_match_prompts(base: dict, flags: dict) -> dict:
    return {
        "description": base["description"],
        "snippet": base["snippet"],
        "guidelines": [g["text"] for g in base.get("guidelines", [])],
    }


def with_transfer_prompts(base: dict, flags: dict, options=None) -> dict:
    guidelines = [g["text"] for g in base.get("guidelines", [])]
    return {
        "description": base["description"],
        "snippet": base["snippet"],
        "guidelines": guidelines,
    }


def with_grep_prompts(base: dict, flags: dict) -> dict:
    return {
        "description": base["description"],
        "snippet": base["snippet"],
        "guidelines": [g["text"] for g in base.get("guidelines", [])],
    }


def with_undo_prompts(base: dict, flags: dict) -> dict:
    guidelines = [g["text"] for g in base.get("guidelines", [])]
    return {
        "description": base["description"],
        "snippet": base["snippet"],
        "guidelines": guidelines,
    }
