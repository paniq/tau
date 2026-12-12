"""Port of tau-ai/src/utils/event-stream.ts: async-iteration event stream.

Thread-based: the producer thread pushes events; consumer threads iterate.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable, Generic, Iterator, Optional, TypeVar

T = TypeVar("T")
R = TypeVar("R")


class EventStream(Generic[T, R]):
    def __init__(self, is_complete: Callable[[T], bool], extract_result: Callable[[T], R]):
        self._lock = threading.Condition()
        self._queue: list[T] = []
        self._waiters: list[list] = []  # each waiter: [event_box|None, done_flag_list]
        self._done = False
        self._final_result: Optional[R] = None
        self._final_set = False
        self._is_complete = is_complete
        self._extract_result = extract_result

    def push(self, event: T) -> None:
        with self._lock:
            if self._done:
                return
            if self._is_complete(event):
                self._done = True
                self._final_result = self._extract_result(event)
                self._final_set = True
            if self._waiters:
                waiter = self._waiters.pop(0)
                waiter["event"] = event
                waiter["delivered"] = True
                self._lock.notify_all()
            else:
                self._queue.append(event)

    def end(self, result: Optional[R] = None) -> None:
        with self._lock:
            self._done = True
            if result is not None:
                self._final_result = result
                self._final_set = True
            for waiter in self._waiters:
                waiter["ended"] = True
            self._waiters.clear()
            self._lock.notify_all()

    def __iter__(self) -> Iterator[T]:
        while True:
            with self._lock:
                if self._queue:
                    event = self._queue.pop(0)
                elif self._done:
                    return
                else:
                    waiter = {"event": None, "delivered": False, "ended": False}
                    self._waiters.append(waiter)
                    while not waiter["delivered"] and not waiter["ended"]:
                        self._lock.wait()
                    if waiter["delivered"]:
                        event = waiter["event"]
                    elif self._queue:
                        event = self._queue.pop(0)
                    else:
                        return
            yield event
    def result(self, timeout: Optional[float] = None) -> R:
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._lock:
            while not self._final_set and not self._done:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise TimeoutError("stream result timeout")
                self._lock.wait(remaining)
            if self._final_set:
                return self._final_result
            raise RuntimeError("stream ended without result")


class AssistantMessageEventStream(EventStream):
    """Event stream of one assistant response; times the final message."""

    def __init__(self) -> None:
        super().__init__(
            lambda event: event.get("type") in ("done", "error"),
            lambda event: event.get("message") if event.get("type") == "done" else event.get("error"),
        )
        self._started_at = int(time.time() * 1000)
        self._started_at_monotonic = time.monotonic()

    def push(self, event: dict) -> None:
        if event.get("type") == "done":
            self._time(event["message"])
        elif event.get("type") == "error":
            self._time(event["error"])
        super().push(event)

    def end(self, result=None) -> None:
        if result is not None:
            self._time(result)
        super().end(result)

    def _time(self, message) -> None:
        if message is None:
            return
        if (
            message.duration_ms is not None
            or message.timestamp < self._started_at
        ):
            return
        message.duration_ms = max(0, round((time.monotonic() - self._started_at_monotonic) * 1000))


def create_assistant_message_event_stream() -> AssistantMessageEventStream:
    return AssistantMessageEventStream()


class AbortSignal:
    """Minimal AbortSignal stand-in: an abort flag with listeners."""

    def __init__(self) -> None:
        self._aborted = False
        self._listeners: list[Callable[[], None]] = []
        self._lock = threading.Lock()

    @property
    def aborted(self) -> bool:
        return self._aborted

    def abort(self, reason: Optional[str] = None) -> None:
        with self._lock:
            if self._aborted:
                return
            self._aborted = True
            listeners = list(self._listeners)
            self._listeners.clear()
        for listener in listeners:
            try:
                listener()
            except Exception:
                pass

    def addEventListener(self, listener: Callable[[], None]) -> None:
        with self._lock:
            if self._aborted:
                return
            self._listeners.append(listener)

    def removeEventListener(self, listener: Callable[[], None]) -> None:
        with self._lock:
            if listener in self._listeners:
                self._listeners.remove(listener)

    def throwIfAborted(self) -> None:
        if self._aborted:
            raise AbortError()


class AbortError(Exception):
    pass