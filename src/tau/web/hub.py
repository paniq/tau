"""Event fan-out from the agent session to browser connections.

The agent emits from its worker thread; each SSE connection drains its own queue
on the server thread. Streaming deltas are coalesced per subscriber: a slow
client replaces the pending update instead of accumulating a backlog of them.
"""

from __future__ import annotations

import itertools
import threading
from collections import deque
from typing import Optional

from .serialize import jsonable

UPDATE_TYPE = "message_update"


class Subscriber:
    def __init__(self):
        self._lock = threading.Lock()
        self.items: deque = deque()
        self._wake = threading.Event()

    def push(self, envelope: dict):
        with self._lock:
            self.items.append(envelope)
            self._wake.set()

    def push_update(self, envelope: dict):
        with self._lock:
            self.items = deque(item for item in self.items if item["data"].get("type") != UPDATE_TYPE)
            self.items.append(envelope)
            self._wake.set()

    def extend(self, envelopes: list):
        with self._lock:
            self.items.extend(envelopes)
            if envelopes:
                self._wake.set()

    def next_batch(self, timeout: float = 0.5) -> list:
        self._wake.wait(timeout)
        self._wake.clear()
        with self._lock:
            batch = list(self.items)
            self.items.clear()
        return batch


class EventHub:
    def __init__(self, ring_size: int = 4000):
        self.ring: deque = deque(maxlen=ring_size)
        self._lock = threading.Lock()
        self._subscribers: list[Subscriber] = []
        self._sequence = itertools.count(1)

    def attach(self, session):
        session.subscribe(self.on_session_event)
        return self

    def on_session_event(self, event: dict):
        try:
            self.publish(event)
        except Exception:
            import traceback
            import sys

            traceback.print_exc(file=sys.stderr)

    def publish(self, event: dict):
        envelope = {"id": next(self._sequence), "data": jsonable(event)}
        with self._lock:
            self.ring.append(envelope)
            subscribers = list(self._subscribers)
        for subscriber in subscribers:
            if envelope["data"].get("type") == UPDATE_TYPE:
                subscriber.push_update(envelope)
            else:
                subscriber.push(envelope)

    def subscribe(self, last_event_id: Optional[int] = None) -> Subscriber:
        subscriber = Subscriber()
        with self._lock:
            self._subscribers.append(subscriber)
            if last_event_id is not None:
                missed = [item for item in self.ring if item["id"] > last_event_id]
            else:
                missed = []
        if missed:
            subscriber.extend(missed)
        return subscriber

    def unsubscribe(self, subscriber: Subscriber):
        with self._lock:
            if subscriber in self._subscribers:
                self._subscribers.remove(subscriber)

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)