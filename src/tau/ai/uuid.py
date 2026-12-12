"""UUIDv7 generator, port of tau-ai/src/utils/uuid.ts."""

from __future__ import annotations

import os
import threading
import time

MAX_UUID_V7_TIMESTAMP = 0xFFFFFFFFFFFF
MAX_SEQUENCE = (1 << 41) - 1

_lock = threading.Lock()
_last_ordinary_timestamp = -1
_sequence = None


def uuidv7(timestamp_ms: int | None = None) -> str:
    global _last_ordinary_timestamp, _sequence
    requested_timestamp = timestamp_ms if timestamp_ms is not None else int(time.time() * 1000)
    if not isinstance(requested_timestamp, int) or requested_timestamp < 0 or requested_timestamp > MAX_UUID_V7_TIMESTAMP:
        raise ValueError(f"UUIDv7 timestamp must be an integer between 0 and {MAX_UUID_V7_TIMESTAMP}")

    with _lock:
        if timestamp_ms is None:
            effective_timestamp = max(requested_timestamp, _last_ordinary_timestamp)
            _last_ordinary_timestamp = effective_timestamp
        else:
            effective_timestamp = requested_timestamp

        rand_bytes = bytearray(os.urandom(16))
        if _sequence is None:
            _sequence = (rand_bytes[1] << 32) | (rand_bytes[2] << 24) | (rand_bytes[3] << 16) | (rand_bytes[4] << 8) | rand_bytes[5]
        else:
            if _sequence == MAX_SEQUENCE:
                raise ValueError("UUIDv7 generator sequence exhausted")
            _sequence += 1
        sequence = _sequence

        for index in range(5, -1, -1):
            rand_bytes[index] = (effective_timestamp >> ((5 - index) * 8)) & 0xFF
        rand_bytes[6] = 0x70 | ((sequence >> 37) & 0x0F)
        rand_bytes[7] = (sequence >> 29) & 0xFF
        rand_bytes[8] = 0x80 | ((sequence >> 23) & 0x3F)
        rand_bytes[9] = (sequence >> 15) & 0xFF
        rand_bytes[10] = (sequence >> 7) & 0xFF
        rand_bytes[11] = ((sequence & 0x7F) << 1) | (rand_bytes[11] & 0x01)

        hex_parts = [f"{b:02x}" for b in rand_bytes]
        return "-".join(
            [
                "".join(hex_parts[0:4]),
                "".join(hex_parts[4:6]),
                "".join(hex_parts[6:8]),
                "".join(hex_parts[8:10]),
                "".join(hex_parts[10:16]),
            ]
        )