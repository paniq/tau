"""Port of core/tools/edit.ts."""

from __future__ import annotations

import json
import os

from ...agent_core.agent_loop import AgentTool, AgentToolResult
from ...ai.types import TextContent
from .edit_diff import (
    apply_edits_to_normalized_content,
    apply_replacements_to_original,
    generate_edit_diff,
    normalize_to_lf,
    split_bom,
)
from .path_utils import resolve_to_cwd
from .read import _mutation_queue

EDIT_TOOL_SYSTEM_PROMPT_CONTRIBUTION = {
    "snippet": "Make precise file edits with exact text replacement, including multiple disjoint edits in one call",
    "guidelines": [
        "Use edit for targeted changes. Batch changes to one file in a single call.",
        "Each edits[].oldText must exactly and uniquely match the original file. Keep matches short and non-overlapping; merge nearby changes without including large unchanged regions.",
    ],
}

_REPLACE_EDIT_SCHEMA = {
    "type": "object",
    "properties": {
        "oldText": {
            "type": "string",
            "description": "Exact text for one targeted replacement. It must be unique in the original file and must not overlap with any other edits[].oldText in the same call.",
        },
        "newText": {"type": "string", "description": "Replacement text for this targeted edit."},
    },
    "required": ["oldText", "newText"],
}

EDIT_SCHEMA = {
    "type": "object",
    "properties": {
        "path": {"type": "string", "description": "Path to the file to edit (relative or absolute)"},
        "edits": {
            "type": "array",
            "items": _REPLACE_EDIT_SCHEMA,
            "description": "One or more targeted replacements. Each edit is matched against the original file, not incrementally. Do not include overlapping or nested edits. If two changes touch the same block or nearby lines, merge them into one edit instead.",
        },
    },
    "required": ["path", "edits"],
}


def _is_single_edit_input(value) -> bool:
    if not isinstance(value, dict):
        return False
    return isinstance(value.get("oldText"), str) and isinstance(value.get("newText"), str)


def prepare_edit_arguments(args):
    """Port of prepareEditArguments: tolerate models sending edits as JSON string or single object."""
    if not isinstance(args, dict):
        return args
    args = dict(args)
    if isinstance(args.get("edits"), str):
        try:
            parsed = json.loads(args["edits"])
            if isinstance(parsed, list):
                args["edits"] = parsed
            elif _is_single_edit_input(parsed):
                args["edits"] = [parsed]
        except json.JSONDecodeError:
            pass
    elif _is_single_edit_input(args.get("edits")):
        args["edits"] = [args["edits"]]

    if not (isinstance(args.get("oldText"), str) and isinstance(args.get("newText"), str)):
        return args
    edits = list(args.get("edits")) if isinstance(args.get("edits"), list) else []
    edits.append({"oldText": args["oldText"], "newText": args["newText"]})
    rest = {k: v for k, v in args.items() if k not in ("oldText", "newText")}
    rest["edits"] = edits
    return rest


def _validate_edit_input(args) -> dict:
    edits = args.get("edits")
    if not isinstance(edits, list) or len(edits) == 0:
        raise ValueError("Edit tool input is invalid. edits must contain at least one replacement.")
    return {"path": args["path"], "edits": edits}


def create_edit_tool(cwd: str):
    def execute(tool_call_id, params, signal=None, on_update=None, ctx=None):
        args = prepare_edit_arguments(params)
        validated = _validate_edit_input(args)
        path = validated["path"]
        edits = validated["edits"]
        absolute_path = resolve_to_cwd(path, (ctx or {}).get("cwd") or cwd)

        def do_edit():
            if signal is not None and signal.aborted:
                raise RuntimeError("Operation aborted")
            if not os.path.exists(absolute_path):
                if signal is not None and signal.aborted:
                    raise RuntimeError("Operation aborted")
                raise ValueError(f"Could not edit file: {path}. Error code: ENOENT.")
            if not os.access(absolute_path, os.R_OK | os.W_OK):
                if signal is not None and signal.aborted:
                    raise RuntimeError("Operation aborted")
                raise ValueError(f"Could not edit file: {path}. Error code: EACCES.")

            with open(absolute_path, "r", encoding="utf-8", errors="surrogateescape") as f:
                raw_content = f.read()
            if signal is not None and signal.aborted:
                raise RuntimeError("Operation aborted")

            bom, content = split_bom(raw_content)
            normalized_content = normalize_to_lf(content)
            applied = apply_edits_to_normalized_content(normalized_content, edits, path)
            edit_diff = generate_edit_diff(path, applied["baseContent"], applied["newContent"], applied["replacements"])
            if signal is not None and signal.aborted:
                raise RuntimeError("Operation aborted")

            final_content = bom + (
                applied["newContent"]
                if content == normalized_content
                else apply_replacements_to_original(content, applied["replacements"])
            )
            with open(absolute_path, "w", encoding="utf-8", errors="surrogateescape") as f:
                f.write(final_content)
            if signal is not None and signal.aborted:
                raise RuntimeError("Operation aborted")

            return AgentToolResult(
                content=[TextContent(text=f"Successfully replaced {len(edits)} block(s) in {path}.")],
                details={
                    "diff": edit_diff["diff"],
                    "patch": edit_diff["patch"],
                    **({"firstChangedLine": edit_diff["firstChangedLine"]} if edit_diff["firstChangedLine"] is not None else {}),
                },
            )

        return _mutation_queue.run(absolute_path, do_edit)

    return AgentTool(
        name="edit",
        label="edit",
        description=(
            "Edit a single file using exact text replacement. Every edits[].oldText must match a unique, "
            "non-overlapping region of the original file. If two changes affect the same block or nearby lines, "
            "merge them into one edit instead of emitting overlapping edits. Do not include large unchanged "
            "regions just to connect distant changes."
        ),
        parameters=EDIT_SCHEMA,
        prepare_arguments=prepare_edit_arguments,
        execute=execute,
    )


edit_prompt_snippet = EDIT_TOOL_SYSTEM_PROMPT_CONTRIBUTION["snippet"]
edit_prompt_guidelines = EDIT_TOOL_SYSTEM_PROMPT_CONTRIBUTION["guidelines"]