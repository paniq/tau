"""Port of tau-mcp/src/output-limit.ts: the 20KB size limit of MCP result text."""

from __future__ import annotations

import math
from typing import Callable, Optional

# Model-facing text of an MCP result beyond this is cut in the middle.
MCP_OUTPUT_MAX_BYTES = 20 * 1024

# Saves data the model cannot get in full and returns where it was saved. `extension` includes the dot.
McpOutputSaver = Callable[[bytes, str], str]


def limit_mcp_content(content: list, save_output: Optional[McpOutputSaver] = None) -> dict:
    """Keep model-facing text within MCP_OUTPUT_MAX_BYTES. Longer text becomes one text block in
    Codex's truncation format, followed by the path of the file with the full text when
    `save_output` is given; images follow it. Content within the limit is returned as it is."""
    combined = "\n".join(block["text"] for block in content if block.get("type") == "text")
    truncation = _truncate_middle(combined, MCP_OUTPUT_MAX_BYTES)
    if truncation is None:
        return {"content": content}
    full_output_path = None
    where = ""
    if save_output:
        try:
            full_output_path = save_output(combined.encode("utf-8"), ".txt")
            where = f"\n\n[Full output: {full_output_path} (read it with offset/limit)]"
        except Exception as error:
            where = f"\n\n[Could not save the full output: {error}]"
    tokens = math.ceil(truncation["total_bytes"] / 4)
    text = (
        f"Warning: truncated output (original token count: {tokens})\n"
        f"Total output lines: {truncation['total_lines']}\n\n"
        f"{truncation['content']}{where}"
    )
    result = {"content": [{"type": "text", "text": text}] + [b for b in content if b.get("type") == "image"]}
    if full_output_path:
        result["fullOutputPath"] = full_output_path
    return result


def _truncate_middle(text: str, max_bytes: int) -> Optional[dict]:
    """Keep the start and the end of `text`, half of `max_bytes` each, and replace the middle with
    a `…N chars truncated…` marker. Cuts only at character boundaries. None when `text` fits."""
    buf = text.encode("utf-8")
    if len(buf) <= max_bytes:
        return None

    def is_boundary(index: int) -> bool:
        return index >= len(buf) or (buf[index] & 0xC0) != 0x80

    head_end = max_bytes // 2
    while head_end > 0 and not is_boundary(head_end):
        head_end -= 1
    tail_start = len(buf) - (max_bytes - max_bytes // 2)
    while tail_start < len(buf) and not is_boundary(tail_start):
        tail_start += 1
    head = buf[:head_end].decode("utf-8")
    tail = buf[tail_start:].decode("utf-8")
    removed_chars = len(buf[head_end:tail_start].decode("utf-8", errors="replace"))
    # A final newline ends the last line instead of starting another.
    lines = len(text.split("\n")) - (1 if text.endswith("\n") else 0)
    return {
        "content": f"{head}…{removed_chars} chars truncated…{tail}",
        "total_bytes": len(buf),
        "total_lines": lines,
    }