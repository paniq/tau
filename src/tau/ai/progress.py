"""Live progress of a provider request, read by the TUI working indicator.

One StreamProgress per agent session. The API adapter and the HTTP layer update
it from the request thread; the TUI reads snapshot() from the render thread.
"""

from __future__ import annotations

import threading
import time

# Rough chars-per-token estimate for streamed content (no tokenizer available).
CHARS_PER_TOKEN = 4


class StreamProgress:
    def __init__(self):
        self._lock = threading.Lock()
        self._clear()

    def _clear(self):
        self._phase = None  # None | "requesting" | "sending" | "receiving"
        self._request_started_at = None
        self._bytes_sent = 0
        self._bytes_received = 0
        self._chars = 0
        self._first_content_at = None

    def clear(self):
        with self._lock:
            self._clear()

    def request_started(self):
        with self._lock:
            self._clear()
            self._phase = "requesting"
            self._request_started_at = time.monotonic()

    def upload_bytes(self, count):
        with self._lock:
            if self._phase is None:
                self._phase = "sending"
                self._request_started_at = self._request_started_at or time.monotonic()
            self._bytes_sent += count

    def headers_received(self):
        with self._lock:
            self._phase = "receiving"

    def receive_bytes(self, count):
        with self._lock:
            self._bytes_received += count

    def content_delta(self, chars):
        if chars <= 0:
            return
        with self._lock:
            if self._first_content_at is None:
                self._first_content_at = time.monotonic()
            self._phase = "receiving"
            self._chars += chars

    def snapshot(self) -> dict:
        now = time.monotonic()
        with self._lock:
            out = {
                "phase": self._phase,
                "bytesSent": self._bytes_sent,
                "bytesReceived": self._bytes_received,
                "tokens": self._chars // CHARS_PER_TOKEN,
            }
            if self._request_started_at is not None:
                out["uploadRate"] = self._bytes_sent / max(now - self._request_started_at, 1e-6)
            if self._first_content_at is not None:
                out["tokenRate"] = out["tokens"] / max(now - self._first_content_at, 1e-6)
            return out