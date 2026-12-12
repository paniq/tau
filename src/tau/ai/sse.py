"""Port of tau-ai/src/utils/sse.ts: server-sent event decoder."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class ServerSentEvent:
    event: Optional[str]
    data: str
    raw: list = field(default_factory=list)


class SseDecoder:
    """Decodes server-sent events from a UTF-8 byte stream.

    Lines end with LF, CRLF or CR; a blank line ends an event.
    """

    def __init__(self) -> None:
        self._pending_line = ""
        self._skip_leading_lf = False
        self._event: Optional[str] = None
        self._data: list[str] = []
        self._raw: list[str] = []

    def push(self, data: bytes) -> list[ServerSentEvent]:
        return self._decode_text(data.decode("utf-8", errors="replace"))

    def end(self) -> list[ServerSentEvent]:
        events = self._decode_text("")
        if self._pending_line:
            self._decode_line(self._pending_line)
        self._pending_line = ""
        self._skip_leading_lf = False
        last = self._flush()
        if last is not None:
            events.append(last)
        return events

    def _decode_text(self, text: str) -> list[ServerSentEvent]:
        events: list[ServerSentEvent] = []
        start = 1 if self._skip_leading_lf and text.startswith("\n") else 0
        if text:
            self._skip_leading_lf = False
        i = start
        while i < len(text):
            char = text[i]
            if char != "\r" and char != "\n":
                i += 1
                continue
            event = self._decode_line(self._pending_line + text[start:i])
            if event is not None:
                events.append(event)
            self._pending_line = ""
            if char == "\r":
                if i + 1 == len(text):
                    self._skip_leading_lf = True
                elif text[i + 1] == "\n":
                    i += 1
            start = i + 1
            i = start
        self._pending_line += text[start:]
        return events

    def _decode_line(self, line: str) -> Optional[ServerSentEvent]:
        if line == "":
            return self._flush()
        self._raw.append(line)
        if line.startswith(":"):
            return None
        colon = line.find(":")
        if colon == -1:
            field_name, value = line, ""
        else:
            field_name, value = line[:colon], line[colon + 1:]
        if value.startswith(" "):
            value = value[1:]
        if field_name == "event":
            self._event = value
        elif field_name == "data":
            self._data.append(value)
        return None

    def _flush(self) -> Optional[ServerSentEvent]:
        if not self._event and not self._data:
            self._event = None
            self._raw = []
            return None
        event = ServerSentEvent(event=self._event, data="\n".join(self._data), raw=list(self._raw))
        self._event = None
        self._data = []
        self._raw = []
        return event