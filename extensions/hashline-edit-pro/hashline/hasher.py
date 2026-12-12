"""Port of src/hashline/hasher.ts — xxHash wrappers.

Uses the ``xxhash`` package (standard xxHash32/xxHash64, the same algorithm the original
extension's xxhash-wasm uses).
"""

from __future__ import annotations

import xxhash

from ..constants import MAX_HASH_SOURCE_BYTES
from ..utils import truncate_to_bytes


def xxh32(data: str, seed: int = 0) -> int:
    return xxhash.xxh32_intdigest(data.encode("utf-8"), seed) & 0xFFFFFFFF


def content_checksum(content: str) -> str:
    return xxhash.xxh64_hexdigest(content.encode("utf-8"))


def canon(line: str) -> str:
    return line.replace("\r", "").rstrip()


def hash_source(line: str) -> str:
    return truncate_to_bytes(canon(line), MAX_HASH_SOURCE_BYTES)


def line_checksum(line: str) -> str:
    return content_checksum(hash_source(line))
