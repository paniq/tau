"""Port of core/tools/truncate.ts: shared output truncation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

DEFAULT_MAX_LINES = 2000
DEFAULT_MAX_BYTES = 50 * 1024
GREP_MAX_LINE_LENGTH = 500


@dataclass
class TruncationResult:
    content: str
    truncated: bool
    truncated_by: Optional[str]  # "lines" | "bytes" | None
    total_lines: int
    total_bytes: int
    output_lines: int
    output_bytes: int
    last_line_partial: bool
    first_line_exceeds_limit: bool
    max_lines: int
    max_bytes: int

    def to_dict(self) -> dict:
        return {
            "truncated": self.truncated,
            "truncatedBy": self.truncated_by,
            "totalLines": self.total_lines,
            "totalBytes": self.total_bytes,
            "outputLines": self.output_lines,
            "outputBytes": self.output_bytes,
            "lastLinePartial": self.last_line_partial,
            "firstLineExceedsLimit": self.first_line_exceeds_limit,
            "maxLines": self.max_lines,
            "maxBytes": self.max_bytes,
        }


def _byte_length(text: str) -> int:
    return len(text.encode("utf-8"))


def _split_lines_for_counting(content: str) -> list:
    if len(content) == 0:
        return []
    lines = content.split("\n")
    if content.endswith("\n"):
        lines.pop()
    return lines


def _is_blank_line(line: str) -> bool:
    return len(line.strip()) == 0


def format_size(size: int) -> str:
    if size < 1024:
        return f"{size}B"
    elif size < 1024 * 1024:
        return f"{size / 1024:.1f}KB"
    else:
        return f"{size / (1024 * 1024):.1f}MB"


def truncate_head(content: str, max_lines: Optional[int] = None, max_bytes: Optional[int] = None) -> TruncationResult:
    max_lines = max_lines if max_lines is not None else DEFAULT_MAX_LINES
    max_bytes = max_bytes if max_bytes is not None else DEFAULT_MAX_BYTES

    total_bytes = _byte_length(content)
    lines = _split_lines_for_counting(content)
    total_lines = len(lines)

    if total_lines <= max_lines and total_bytes <= max_bytes:
        return TruncationResult(
            content=content, truncated=False, truncated_by=None, total_lines=total_lines, total_bytes=total_bytes,
            output_lines=total_lines, output_bytes=total_bytes, last_line_partial=False,
            first_line_exceeds_limit=False, max_lines=max_lines, max_bytes=max_bytes,
        )

    first_line_bytes = _byte_length(lines[0]) if lines else 0
    if first_line_bytes > max_bytes:
        return TruncationResult(
            content="", truncated=True, truncated_by="bytes", total_lines=total_lines, total_bytes=total_bytes,
            output_lines=0, output_bytes=0, last_line_partial=False, first_line_exceeds_limit=True,
            max_lines=max_lines, max_bytes=max_bytes,
        )

    output_lines: list = []
    output_bytes_count = 0
    truncated_by = "lines"
    for i in range(min(len(lines), max_lines)):
        line = lines[i]
        line_bytes = _byte_length(line) + (1 if i > 0 else 0)
        if output_bytes_count + line_bytes > max_bytes:
            truncated_by = "bytes"
            break
        output_lines.append(line)
        output_bytes_count += line_bytes

    output_content = "\n".join(output_lines)
    final_output_bytes = _byte_length(output_content)
    return TruncationResult(
        content=output_content, truncated=True, truncated_by=truncated_by, total_lines=total_lines,
        total_bytes=total_bytes, output_lines=len(output_lines), output_bytes=final_output_bytes,
        last_line_partial=False, first_line_exceeds_limit=False, max_lines=max_lines, max_bytes=max_bytes,
    )


def _truncate_string_to_bytes_from_end(text: str, max_bytes: int) -> str:
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text
    start = len(data) - max_bytes
    while start < len(data) and (data[start] & 0xC0) == 0x80:
        start += 1
    return data[start:].decode("utf-8", errors="replace")


def truncate_tail(content: str, max_lines: Optional[int] = None, max_bytes: Optional[int] = None) -> TruncationResult:
    max_lines = max_lines if max_lines is not None else DEFAULT_MAX_LINES
    max_bytes = max_bytes if max_bytes is not None else DEFAULT_MAX_BYTES

    total_bytes = _byte_length(content)
    lines = _split_lines_for_counting(content)
    total_lines = len(lines)

    if total_lines <= max_lines and total_bytes <= max_bytes:
        return TruncationResult(
            content=content, truncated=False, truncated_by=None, total_lines=total_lines, total_bytes=total_bytes,
            output_lines=total_lines, output_bytes=total_bytes, last_line_partial=False,
            first_line_exceeds_limit=False, max_lines=max_lines, max_bytes=max_bytes,
        )

    output_lines: list = []
    output_bytes_count = 0
    truncated_by = "lines"
    last_line_partial = False

    i = len(lines) - 1
    while i >= 0 and len(output_lines) < max_lines:
        line = lines[i]
        line_bytes = _byte_length(line) + (1 if output_lines else 0)
        if output_bytes_count + line_bytes > max_bytes:
            truncated_by = "bytes"
            remaining_bytes = max_bytes - output_bytes_count - (1 if output_lines else 0)
            if len(output_lines) == 0 or (not _is_blank_line(line) and all(_is_blank_line(x) for x in output_lines) and remaining_bytes > 0):
                truncated_line = _truncate_string_to_bytes_from_end(line, remaining_bytes)
                output_lines.insert(0, truncated_line)
                output_bytes_count += line_bytes - _byte_length(line) + _byte_length(truncated_line)
                last_line_partial = True
            break
        output_lines.insert(0, line)
        output_bytes_count += line_bytes
        i -= 1

    if len(output_lines) >= max_lines and output_bytes_count <= max_bytes:
        truncated_by = "lines"

    output_content = "\n".join(output_lines)
    final_output_bytes = _byte_length(output_content)
    return TruncationResult(
        content=output_content, truncated=True, truncated_by=truncated_by, total_lines=total_lines,
        total_bytes=total_bytes, output_lines=len(output_lines), output_bytes=final_output_bytes,
        last_line_partial=last_line_partial, first_line_exceeds_limit=False, max_lines=max_lines, max_bytes=max_bytes,
    )


def truncate_line(line: str, max_chars: int = GREP_MAX_LINE_LENGTH):
    if len(line) <= max_chars:
        return {"text": line, "wasTruncated": False}
    return {"text": f"{line[:max_chars]}... [truncated]", "wasTruncated": True}