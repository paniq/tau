"""Port of core/tools/output-accumulator.ts: bounded streaming output tracking."""

from __future__ import annotations

import codecs
import os
import tempfile
from dataclasses import dataclass
from typing import Optional

from .truncate import DEFAULT_MAX_BYTES, DEFAULT_MAX_LINES, TruncationResult, truncate_tail


@dataclass
class OutputFileResult:
    kind: str  # "saved" | "failed"
    path: Optional[str] = None
    error: Optional[str] = None


@dataclass
class OutputSnapshot:
    content: str
    truncation: TruncationResult
    full_output_file: Optional[OutputFileResult] = None


@dataclass
class FullOutput:
    content: str
    truncated: bool


def _byte_length(text: str) -> int:
    return len(text.encode("utf-8"))


class _TempFileStream:
    """A file that streamed output lands in, ported from utils/output-files.ts.

    Open, write and close failures never raise: they arrive later through `result`, because
    an unhandled one would take the process down. The first failure removes the file, since a
    partial file would pass for the full output. Closing a good file still leaves it readable,
    so `result` keeps reporting the path.
    """

    def __init__(self, prefix: str, suffix: str):
        self._error: Optional[str] = None
        self._path: Optional[str] = None
        self._file = None
        try:
            fd, self._path = tempfile.mkstemp(prefix=prefix, suffix=suffix)
            self._file = os.fdopen(fd, "wb")
        except OSError as error:
            self._error = str(error)
            self._path = None

    @property
    def result(self) -> OutputFileResult:
        if self._error or self._path is None:
            return OutputFileResult(kind="failed", error=self._error or "unknown error")
        return OutputFileResult(kind="saved", path=self._path)

    def _fail(self, error: OSError) -> None:
        self._error = str(error)
        if self._path:
            try:
                os.unlink(self._path)
            except OSError:
                pass
            self._path = None

    def write(self, data: bytes) -> None:
        if self._file is None or self._error:
            return
        try:
            self._file.write(data)
        except OSError as error:
            self._fail(error)

    def close(self) -> None:
        if self._file is None:
            return
        try:
            self._file.close()
        except OSError as error:
            self._fail(error)
        finally:
            self._file = None


class OutputAccumulator:
    def __init__(self, max_lines=None, max_bytes=None, temp_file_prefix: str = "tau-output"):
        self.max_lines = max_lines if max_lines is not None else DEFAULT_MAX_LINES
        self.max_bytes = max_bytes if max_bytes is not None else DEFAULT_MAX_BYTES
        self.max_rolling_bytes = max(self.max_bytes * 2, 1)
        self.temp_file_prefix = temp_file_prefix
        self._decoder = codecs.getincrementaldecoder("utf-8")()
        self._raw_chunks: list[bytes] = []
        self._tail_text = ""
        self._tail_bytes = 0
        self._tail_starts_at_line_boundary = True
        self._total_raw_bytes = 0
        self._total_decoded_bytes = 0
        self._completed_lines = 0
        self._total_lines = 0
        self._current_line_bytes = 0
        self._has_open_line = False
        self._finished = False
        self._temp_file: Optional[_TempFileStream] = None

    def append(self, data: bytes) -> None:
        if self._finished:
            raise RuntimeError("Cannot append to a finished output accumulator")
        self._total_raw_bytes += len(data)
        self._append_decoded_text(self._decoder.decode(data))
        if self._temp_file is not None or self._should_use_temp_file():
            self._ensure_temp_file().write(data)
        elif len(data) > 0:
            self._raw_chunks.append(data)

    def finish(self) -> None:
        if self._finished:
            return
        self._finished = True
        self._append_decoded_text(self._decoder.decode(b"", final=True))
        if self._should_use_temp_file():
            self._ensure_temp_file()

    def snapshot(self, persist_if_truncated: bool = False) -> OutputSnapshot:
        tail_truncation = truncate_tail(self._get_retained_text(), self.max_lines, self.max_bytes)
        truncated = self._total_lines > self.max_lines or self._total_decoded_bytes > self.max_bytes
        if truncated:
            truncated_by = tail_truncation.truncated_by or ("bytes" if self._total_decoded_bytes > self.max_bytes else "lines")
        else:
            truncated_by = None
        truncation = TruncationResult(
            content=tail_truncation.content,
            truncated=truncated,
            truncated_by=truncated_by,
            total_lines=self._total_lines,
            total_bytes=self._total_decoded_bytes,
            output_lines=tail_truncation.output_lines,
            output_bytes=tail_truncation.output_bytes,
            last_line_partial=tail_truncation.last_line_partial,
            first_line_exceeds_limit=tail_truncation.first_line_exceeds_limit,
            max_lines=self.max_lines,
            max_bytes=self.max_bytes,
        )
        if persist_if_truncated and truncation.truncated:
            self._ensure_temp_file()
        return OutputSnapshot(
            content=truncation.content,
            truncation=truncation,
            full_output_file=self._temp_file.result if self._temp_file is not None else None,
        )

    def close_temp_file(self) -> None:
        if self._temp_file is not None:
            self._temp_file.close()

    def read_full_output(self, max_bytes: int) -> FullOutput:
        full_output_file = self._temp_file.result if self._temp_file is not None else None
        if full_output_file is None or full_output_file.kind == "failed":
            if full_output_file is None:
                return FullOutput(content=b"".join(self._raw_chunks).decode("utf-8", errors="replace"), truncated=False)
            return self._read_retained_output(max_bytes)
        path = full_output_file.path
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            return self._read_retained_output(max_bytes)
        size = len(data)
        if size <= max_bytes:
            return FullOutput(content=data.decode("utf-8", errors="replace"), truncated=False)
        head_bytes = max_bytes // 2
        tail_bytes = max_bytes - head_bytes
        head = data[:head_bytes]
        tail = data[size - tail_bytes:]
        head_text = head.decode("utf-8", errors="replace")
        tail_start = 0
        while tail_start < len(tail) and (tail[tail_start] & 0xC0) == 0x80:
            tail_start += 1
        tail_text = tail[tail_start:].decode("utf-8", errors="replace")
        omitted = size - head_bytes - tail_bytes
        return FullOutput(content=f"{head_text}\n\n[... {omitted} bytes omitted ...]\n\n{tail_text}", truncated=True)

    def get_last_line_bytes(self) -> int:
        return self._current_line_bytes

    def _append_decoded_text(self, text: str) -> None:
        if not text:
            return
        size = _byte_length(text)
        self._total_decoded_bytes += size
        self._tail_text += text
        self._tail_bytes += size
        if self._tail_bytes > self.max_rolling_bytes * 2:
            self._trim_tail()

        newlines = 0
        last_newline = -1
        i = text.find("\n")
        while i != -1:
            newlines += 1
            last_newline = i
            i = text.find("\n", i + 1)
        if newlines == 0:
            self._current_line_bytes += size
            self._has_open_line = True
        else:
            self._completed_lines += newlines
            tail = text[last_newline + 1:]
            self._current_line_bytes = _byte_length(tail)
            self._has_open_line = len(tail) > 0
        self._total_lines = self._completed_lines + (1 if self._has_open_line else 0)

    def _trim_tail(self) -> None:
        buffer = self._tail_text.encode("utf-8")
        if len(buffer) <= self.max_rolling_bytes:
            self._tail_bytes = len(buffer)
            return
        start = len(buffer) - self.max_rolling_bytes
        while start < len(buffer) and (buffer[start] & 0xC0) == 0x80:
            start += 1
        self._tail_starts_at_line_boundary = self._tail_starts_at_line_boundary if start == 0 else buffer[start - 1] == 0x0A
        self._tail_text = buffer[start:].decode("utf-8", errors="replace")
        self._tail_bytes = _byte_length(self._tail_text)

    def _get_retained_text(self) -> str:
        clipped_text = self._get_snapshot_text()
        return self._tail_text if not clipped_text.strip() else clipped_text

    def _read_retained_output(self, max_bytes: int) -> FullOutput:
        data = self._get_retained_text().encode("utf-8")
        if len(data) > max_bytes:
            start = len(data) - max_bytes
            while start < len(data) and (data[start] & 0xC0) == 0x80:
                start += 1
            data = data[start:]
        tail = data.decode("utf-8", errors="replace")
        omitted = self._total_decoded_bytes - len(data)
        if omitted == 0:
            return FullOutput(content=tail, truncated=False)
        return FullOutput(content=f"[... {omitted} bytes omitted ...]\n\n{tail}", truncated=True)

    def _get_snapshot_text(self) -> str:
        if self._tail_starts_at_line_boundary:
            return self._tail_text
        first_newline = self._tail_text.find("\n")
        return self._tail_text if first_newline == -1 else self._tail_text[first_newline + 1:]

    def _should_use_temp_file(self) -> bool:
        return (
            self._total_raw_bytes > self.max_bytes
            or self._total_decoded_bytes > self.max_bytes
            or self._total_lines > self.max_lines
        )

    def _ensure_temp_file(self) -> _TempFileStream:
        if self._temp_file is not None:
            return self._temp_file
        temp_file = _TempFileStream(self.temp_file_prefix, ".log")
        self._temp_file = temp_file
        for chunk in self._raw_chunks:
            temp_file.write(chunk)
        self._raw_chunks = []
        return temp_file