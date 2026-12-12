"""Event bus for extension event dispatch.

A minimal publish/subscribe hub. Extensions subscribe with ``api.on(event, handler)``;
the host emits events. Handlers may be sync or return a result dict that the emitter
consumes (e.g. ``tool_result`` returning ``{"content": [...]}``).
"""

from __future__ import annotations

import threading
from typing import Callable, Dict, List


class EventBus:
    def __init__(self):
        self._handlers: Dict[str, List[Callable]] = {}
        self._lock = threading.RLock()

    def on(self, event: str, handler: Callable) -> Callable:
        """Subscribe ``handler`` to ``event``; returns an unsubscribe function."""
        with self._lock:
            self._handlers.setdefault(event, []).append(handler)

        def unsubscribe() -> None:
            with self._lock:
                handlers = self._handlers.get(event, [])
                if handler in handlers:
                    handlers.remove(handler)

        return unsubscribe

    def handlers(self, event: str) -> List[Callable]:
        with self._lock:
            return list(self._handlers.get(event, []))

    def emit(self, event: str, *args):
        """Call every handler for ``event``; returns the list of non-None results."""
        results = []
        for handler in self.handlers(event):
            result = handler(*args)
            if result is not None:
                results.append(result)
        return results

    def clear(self) -> None:
        with self._lock:
            self._handlers.clear()
