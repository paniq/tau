"""Port of src/read.ts — the anchored read tool."""

from __future__ import annotations

import os

from ..constants import MAX_OVERSIZED_WARNING_LINES
from ..file_kind import load_file_kind_and_text
from ..file_reader import read_norm_file, safe_snap_id
from ..hashline.hash import HASH_SEP, MAX_HASH_LINES
from ..hashline.resolve import fmt_region, fmt_row
from ..hashline.hasher import line_checksum
from ..paths import to_cwd
from ..utils import abort_if, is_rec, make_prepare_arguments, split_lines, vis_lines
from ..prompts import load_p, load_guidelines
from ..edit_common import with_read_prompts, DEFAULT_EDIT_FLAGS, stale_anchor_message
from ..validation import val_access
from .. import anchor_registry
from ..served import serve_rows
from .. import hash_store

try:
    from tau.coding_agent.tools.truncate import truncate_head, format_size, DEFAULT_MAX_BYTES, DEFAULT_MAX_LINES
except Exception:  # pragma: no cover
    DEFAULT_MAX_BYTES = 50 * 1024
    DEFAULT_MAX_LINES = 2000

    def format_size(size):
        return f"{size}B"

    def truncate_head(content, max_lines=None, max_bytes=None):
        raise NotImplementedError

R_DESC = load_p("../tool-prompts/read.md")
R_SNIPPET = load_p("../tool-prompts/read-snippet.md")


def _read_guide():
    return load_guidelines("../tool-prompts/read-guidelines.md")


def _norm_pos_int(value, name):
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError(f'[E_BAD_SHAPE] Read request field "{name}" must be a positive integer.')
    return value


def _th(content, max_bytes, max_lines):
    """tau truncate_head adapted to the extension's TruncationResult field names."""
    r = truncate_head(content, max_lines=max_lines, max_bytes=max_bytes)
    return {
        "content": r.content,
        "truncated": r.truncated,
        "truncatedBy": r.truncated_by,
        "outputLines": r.output_lines,
        "lastLinePartial": r.last_line_partial,
        "maxBytes": r.max_bytes,
    }


def format_pagination_hint(start_line, end_line, total_lines, next_offset, last_anchor=None, byte_limit=None):
    size_suffix = f" ({format_size(byte_limit)} limit)" if byte_limit is not None else ""
    cont = last_anchor if last_anchor else next_offset
    return f"[Showing lines {start_line}-{end_line} of {total_lines}{size_suffix}. Use offset={cont} to continue.]"


def fmt_read_preview(text, options, precomputed_hashes=None, path=None, max_line_bytes=DEFAULT_MAX_BYTES, max_trunc_lines=DEFAULT_MAX_LINES):
    all_lines = vis_lines(text)
    total_lines = len(all_lines)
    start_line = _norm_pos_int(options.get("offset"), "offset") or 1

    if total_lines == 0:
        if start_line == 1:
            all_hashes = precomputed_hashes if precomputed_hashes is not None else (
                _line_hashes(text, path) if path else _line_hashes(text)
            )
            empty_hash = all_hashes[0] if all_hashes else ""
            return {
                "text": f"{empty_hash}{HASH_SEP}\n[File is empty. Use replace to insert content.]",
                "servedHashes": [empty_hash] if empty_hash else [],
                "totalLines": 0, "startLine": start_line, "nextOffset": None,
                "truncation": None, "blockedByLongLine": False,
            }
        return {
            "text": f"Offset {start_line} is beyond end of file (0 lines). Use replace to insert content.",
            "servedHashes": [], "totalLines": 0, "startLine": start_line,
            "nextOffset": None, "truncation": None, "blockedByLongLine": False,
        }
    if start_line > total_lines:
        return {
            "text": (
                f"Offset {start_line} is beyond end of file ({total_lines} lines total). "
                f"Use offset=1 to read from the start, or offset={total_lines} to read the last line."
            ),
            "servedHashes": [], "totalLines": total_lines, "startLine": start_line,
            "nextOffset": None, "truncation": None, "blockedByLongLine": False,
        }

    limit = _norm_pos_int(options.get("limit"), "limit")
    end_idx = min(start_line - 1 + limit, total_lines) if limit else total_lines
    selected = all_lines[start_line - 1 : end_idx]
    all_hashes = precomputed_hashes if precomputed_hashes is not None else (
        _line_hashes(text, path) if path else _line_hashes(text)
    )
    selected_hashes = all_hashes[start_line - 1 : end_idx]
    formatted = fmt_region(selected_hashes, selected)

    truncation = _th(formatted, max_line_bytes, max_trunc_lines)
    preview = truncation["content"]
    next_offset = None
    shown_count = 0 if truncation["content"] == "" else len(truncation["content"].split("\n"))
    served_hashes = selected_hashes[:shown_count]
    if truncation["truncated"]:
        end_line_display = start_line + truncation["outputLines"] - 1
        next_offset = end_line_display + 1
        if truncation["truncatedBy"] == "lines":
            preview += f"\n\n{format_pagination_hint(start_line, end_line_display, total_lines, next_offset, served_hashes[-1] if served_hashes else None)}"
        else:
            preview += f"\n\n{format_pagination_hint(start_line, end_line_display, total_lines, next_offset, served_hashes[-1] if served_hashes else None, truncation['maxBytes'])}"
    elif end_idx < total_lines:
        next_offset = end_idx + 1
        preview += f"\n\n{format_pagination_hint(start_line, end_idx, total_lines, next_offset, served_hashes[-1] if served_hashes else None)}"

    return {
        "text": preview,
        "truncation": truncation if truncation["truncated"] else None,
        "nextOffset": next_offset,
        "servedHashes": served_hashes,
        "totalLines": total_lines,
        "startLine": start_line,
        "blockedByLongLine": False,
    }


def _line_hashes(text, path=None):
    from ..hashline.hash import line_hashes

    return line_hashes(text, path)


def resolve_read_offset(offset, file_lines, file_hashes, resolved_path):
    from ..hashline.parse import parse_hash_ref
    from ..hashline.resolve import resolve_anchor_line, AnchorMismatchError

    if offset is None or isinstance(offset, int):
        return offset
    numeric = str(offset).strip()
    if numeric and numeric.lstrip("-").isdigit():
        return int(numeric)
    ref = parse_hash_ref(numeric)
    owner = anchor_registry.owner_of(ref["hash"])
    if owner is None:
        raise ValueError(stale_anchor_message(ref["hash"], "Use a line number, or read again for fresh anchors."))
    if owner["path"] != resolved_path:
        raise ValueError(
            f'[E_STALE_ANCHOR] "{ref["hash"]}" is owned by {owner["path"]}. '
            f"Use a line number, or read {owner['path']} to use that anchor."
        )
    try:
        return resolve_anchor_line(ref, file_lines, file_hashes, resolved_path)
    except AnchorMismatchError as error:
        anchor_registry.adopt_anchors(resolved_path, error.feedback_map)
        raise


READ_SCHEMA = {
    "type": "object",
    "properties": {
        "path": {"type": "string", "description": "Path to the file to read (relative or absolute)"},
        "offset": {
            "description": "Line number (1-indexed) or a served anchor to start reading from",
            "anyOf": [{"type": "integer", "minimum": 1}, {"type": "string"}],
        },
        "limit": {"type": "integer", "minimum": 1, "description": "Maximum number of lines to read from offset"},
    },
    "required": ["path"],
}




def _image_result(absolute_path: str, mime_type: str):
    """Read an image as an attachment, matching the built-in read tool's image behavior."""
    import base64

    from tau.agent_core.agent_loop import AgentToolResult
    from tau.ai.types import ImageContent, TextContent

    with open(absolute_path, "rb") as f:
        data = f.read()
    note = f"Read image file [{mime_type}]"
    return AgentToolResult(
        content=[
            TextContent(text=note),
            ImageContent(data=base64.b64encode(data).decode("ascii"), mime_type=mime_type),
        ],
        details=None,
    )
def reg_read(api, flags=None):
    flags = flags or DEFAULT_EDIT_FLAGS
    prompted = with_read_prompts({"description": R_DESC, "snippet": R_SNIPPET, "guidelines": _read_guide()}, flags)

    def execute(tool_call_id, params, signal=None, on_update=None, ctx=None):
        from tau.agent_core.agent_loop import AgentToolResult
        from tau.ai.types import TextContent

        cwd = (ctx or {}).get("cwd") if isinstance(ctx, dict) else getattr(ctx, "cwd", None)
        raw_path = params["path"]
        absolute_path = to_cwd(raw_path, cwd)
        abort_if(signal)
        val_access(absolute_path, raw_path)
        abort_if(signal)

        file = load_file_kind_and_text(absolute_path, {"maxLines": MAX_HASH_LINES, "displayPath": raw_path})
        if file["kind"] == "image":
            return _image_result(absolute_path, file["mimeType"])
        if file["kind"] != "text":
            from ..validation import val_kind

            val_kind(file, raw_path)
            raise ValueError(f"[E_NOT_TEXT] Cannot read {raw_path} as text.")

        store = hash_store.load_hash_store()
        norm = read_norm_file(raw_path, cwd, {"signal": signal, "preloadedFile": file, "maxLines": MAX_HASH_LINES, "store": store})
        normalized = norm["normalized"]
        file_hashes = norm["fileHashes"]
        resolved_path = norm["absolutePath"]
        file_lines = split_lines(normalized)
        offset = resolve_read_offset(params.get("offset"), file_lines, file_hashes, resolved_path)
        preview = fmt_read_preview(normalized, {"offset": offset, "limit": params.get("limit")}, file_hashes, resolved_path)
        serve_rows(resolved_path, file_hashes, file_lines, preview["servedHashes"])
        snapshot_id = safe_snap_id(absolute_path, "read")

        notices = []
        if norm.get("hadUtf8DecodeErrors"):
            notices.append("[Non-UTF-8 bytes shown as U+FFFD; editing rewrites the file as UTF-8.]")
        reclaim = anchor_registry.format_anchor_reclaim_notice(anchor_registry.take_reclaimed_paths())
        if reclaim:
            notices.append(reclaim)
        preview_text = "\n\n".join([preview["text"], *notices])

        details = {"truncation": preview["truncation"], "snapshotId": snapshot_id, "offset": preview["startLine"]}
        if preview["nextOffset"] is not None:
            details["nextOffset"] = preview["nextOffset"]
        return AgentToolResult(content=[TextContent(text=preview_text)], details=details)

    return {
        "name": "read",
        "label": "Read",
        "description": prompted["description"],
        "promptSnippet": prompted["snippet"],
        "promptGuidelines": prompted["guidelines"],
        "prepareArguments": make_prepare_arguments(),
        "parameters": READ_SCHEMA,
        "executionMode": "sequential",
        "execute": execute,
    }
