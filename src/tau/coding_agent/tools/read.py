"""Port of core/tools/read.ts."""

from __future__ import annotations

import base64
import os
import threading

from ...agent_core.agent_loop import AgentTool, AgentToolResult
from ...ai.types import ImageContent, TextContent
from .path_utils import resolve_read_path
from .truncate import DEFAULT_MAX_BYTES, DEFAULT_MAX_LINES, format_size, truncate_head

READ_TOOL_SYSTEM_PROMPT_CONTRIBUTION = {
    "snippet": "Read file contents",
    "guidelines": ["Use read to examine files instead of cat or sed."],
}

READ_SCHEMA = {
    "type": "object",
    "properties": {
        "path": {"type": "string", "description": "Path to the file to read (relative or absolute)"},
        "offset": {"type": "number", "description": "Line number to start reading from (1-indexed)"},
        "limit": {"type": "number", "description": "Maximum number of lines to read"},
    },
    "required": ["path"],
}

READ_OUTPUT_SCHEMA = {
    "anyOf": [
        {"type": "string"},
        {
            "type": "object",
            "properties": {
                "type": {"type": "string", "const": "image"},
                "data": {"type": "string"},
                "mimeType": {"type": "string"},
                "note": {"type": "string"},
            },
            "required": ["type", "data", "mimeType", "note"],
        },
    ]
}

IMAGE_SIGNATURES = [
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"BM", "image/bmp"),
]


def detect_image_mime_type(absolute_path: str):
    try:
        with open(absolute_path, "rb") as f:
            head = f.read(16)
    except OSError:
        return None
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    for signature, mime in IMAGE_SIGNATURES:
        if head.startswith(signature):
            return mime
    return None


def _to_read_output(content: list):
    text = next((b.text for b in content if getattr(b, "type", None) == "text"), "")
    image = next((b for b in content if getattr(b, "type", None) == "image"), None)
    if image:
        return {"type": "image", "data": image.data, "mimeType": image.mime_type, "note": text}
    return text


class _FileMutationQueue:
    """Serializes mutations per absolute path, port of file-mutation-queue.ts."""

    def __init__(self):
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    def run(self, absolute_path: str, fn):
        with self._guard:
            lock = self._locks.setdefault(absolute_path, threading.Lock())
        with lock:
            return fn()


_mutation_queue = _FileMutationQueue()


def create_read_tool(cwd: str, auto_resize_images: bool = True):
    def execute(tool_call_id, params, signal=None, on_update=None, ctx=None):
        if signal is not None and signal.aborted:
            raise RuntimeError("Operation aborted")
        path = params["path"]
        offset = params.get("offset")
        limit = params.get("limit")
        effective_cwd = (ctx or {}).get("cwd") or cwd
        absolute_path = resolve_read_path(path, effective_cwd)

        if not os.access(absolute_path, os.R_OK):
            raise PermissionError(f"Permission denied: {absolute_path}")

        mime_type = detect_image_mime_type(absolute_path)
        content = None
        details = None
        structured = None

        if mime_type:
            with open(absolute_path, "rb") as f:
                data = f.read()
            if auto_resize_images:
                # Resizing needs an image library; the port keeps images as-is and
                # reports the same shape processImage() would on success.
                pass
            text_note = f"Read image file [{mime_type}]"
            content = [
                TextContent(text=text_note),
                ImageContent(data=base64.b64encode(data).decode("ascii"), mime_type=mime_type),
            ]
            structured = {
                "type": "image",
                "data": content[1].data,
                "mimeType": mime_type,
                "note": text_note,
            }
        else:
            with open(absolute_path, "r", encoding="utf-8", errors="replace") as f:
                file_text = f.read()
            all_lines = file_text.split("\n")
            total_file_lines = len(all_lines)
            start_line = max(0, int(offset) - 1) if offset else 0
            start_line_display = start_line + 1
            end_line = None if limit is None else min(start_line + int(limit), total_file_lines)
            selected = "\n".join(all_lines[start_line:end_line])
            truncation = truncate_head(selected)

            if start_line >= total_file_lines:
                raise ValueError(f"Offset {offset} is beyond end of file ({total_file_lines} lines total)")

            user_limited_lines = None if limit is None else min(start_line + int(limit), total_file_lines) - start_line
            if truncation.first_line_exceeds_limit:
                first_line_size = format_size(len(all_lines[start_line].encode("utf-8")))
                output_text = (
                    f"[Line {start_line_display} is {first_line_size}, exceeds {format_size(DEFAULT_MAX_BYTES)} limit. "
                    f"Use bash: sed -n '{start_line_display}p' {path} | head -c {DEFAULT_MAX_BYTES}]"
                )
                details = {"truncation": truncation.to_dict()}
            elif truncation.truncated:
                end_line_display = start_line_display + truncation.output_lines - 1
                next_offset = end_line_display + 1
                output_text = truncation.content
                if truncation.truncated_by == "lines":
                    output_text += f"\n\n[Showing lines {start_line_display}-{end_line_display} of {total_file_lines}. Use offset={next_offset} to continue.]"
                else:
                    output_text += f"\n\n[Showing lines {start_line_display}-{end_line_display} of {total_file_lines} ({format_size(DEFAULT_MAX_BYTES)} limit). Use offset={next_offset} to continue.]"
                details = {"truncation": truncation.to_dict()}
            elif user_limited_lines is not None and start_line + user_limited_lines < total_file_lines:
                remaining = total_file_lines - (start_line + user_limited_lines)
                next_offset = start_line + user_limited_lines + 1
                output_text = f"{truncation.content}\n\n[{remaining} more lines in file. Use offset={next_offset} to continue.]"
            else:
                output_text = truncation.content
            content = [TextContent(text=output_text)]
            structured = output_text

        if signal is not None and signal.aborted:
            raise RuntimeError("Operation aborted")
        result = AgentToolResult(content=content, details=details, structured_content=structured)
        return result

    return AgentTool(
        name="read",
        label="read",
        description=(
            f"Read the contents of a file. Supports text files and images (jpg, png, gif, webp, bmp). "
            f"Images are sent as attachments. For text files, output is truncated to {DEFAULT_MAX_LINES} lines "
            f"or {DEFAULT_MAX_BYTES // 1024}KB (whichever is hit first). Use offset/limit for large files. "
            f"When you need the full file, continue with offset until complete."
        ),
        parameters=READ_SCHEMA,
        output_schema=READ_OUTPUT_SCHEMA,
        execute=execute,
    )


read_prompt_snippet = READ_TOOL_SYSTEM_PROMPT_CONTRIBUTION["snippet"]
read_prompt_guidelines = READ_TOOL_SYSTEM_PROMPT_CONTRIBUTION["guidelines"]