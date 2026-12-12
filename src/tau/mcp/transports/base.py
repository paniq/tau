"""Port of tau-mcp/src/transports/transport.ts."""

from __future__ import annotations

import threading
from typing import Callable, List

DEFAULT_MAX_MESSAGE_BYTES = 16 * 1024 * 1024


class TransportEvents:
    """Listener bookkeeping shared by transports. close fires at most once."""

    def __init__(self):
        self._message_listeners: List[Callable] = []
        self._error_listeners: List[Callable] = []
        self._close_listeners: List[Callable] = []
        self._lock = threading.Lock()
        self._close_emitted = False

    def on_message(self, listener: Callable) -> Callable:
        with self._lock:
            self._message_listeners.append(listener)

        def dispose():
            with self._lock:
                if listener in self._message_listeners:
                    self._message_listeners.remove(listener)

        return dispose

    def on_error(self, listener: Callable) -> Callable:
        with self._lock:
            self._error_listeners.append(listener)

        def dispose():
            with self._lock:
                if listener in self._error_listeners:
                    self._error_listeners.remove(listener)

        return dispose

    def on_close(self, listener: Callable) -> Callable:
        with self._lock:
            self._close_listeners.append(listener)

        def dispose():
            with self._lock:
                if listener in self._close_listeners:
                    self._close_listeners.remove(listener)

        return dispose

    def emit_message(self, message: dict):
        with self._lock:
            listeners = list(self._message_listeners)
        for listener in listeners:
            listener(message)

    def emit_error(self, error):
        normalized = error if isinstance(error, Exception) else Exception(str(error))
        with self._lock:
            listeners = list(self._error_listeners)
        for listener in listeners:
            listener(normalized)

    def emit_close(self):
        with self._lock:
            if self._close_emitted:
                return
            self._close_emitted = True
            listeners = list(self._close_listeners)
        for listener in listeners:
            listener()