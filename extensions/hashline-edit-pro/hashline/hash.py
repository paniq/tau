"""Port of src/hashline/hash.ts — anchor assignment and hash-row helpers."""

from __future__ import annotations

import re
from typing import Optional

from .alphabet import HASH_LEN, anchor_at, anchor_count
from .hasher import canon, hash_source, line_checksum, xxh32
from ..utils import get_cached, split_lines

ANCHOR_LEN = HASH_LEN
HASH_SEP = "│"
HASH_SPACE = anchor_count()
MAX_HASH_LINES = HASH_SPACE
HASH_PROBE_STRIDE = 836286

HL_PREFIX_PLUS_RE = re.compile(rf"^\+[A-Za-z]{{{HASH_LEN},{HASH_LEN + 1}}}│")
HL_PREFIX_MINUS_RE = re.compile(rf"^-(?:[A-Za-z]{{{HASH_LEN},{HASH_LEN + 1}}}│| {{{ANCHOR_LEN}}}│)")
HL_BARE_PREFIX_RE = re.compile(rf"^\s*([A-Za-z]{{{HASH_LEN},{HASH_LEN + 1}}})│")


def _next_zero_bit(used: set, start: int) -> int:
    total = HASH_SPACE
    idx = start % total
    for _ in range(total):
        if idx not in used:
            return idx
        idx += HASH_PROBE_STRIDE
        if idx >= total:
            idx -= total
    raise ValueError(
        f"[E_FILE_TOO_LARGE] File exceeds the {HASH_SPACE}-line hashline limit; "
        "use write for very large files."
    )


def _assign_hash(used: set, base_idx: int, hint: list) -> str:
    if base_idx not in used:
        used.add(base_idx)
        hint[0] = base_idx + HASH_PROBE_STRIDE
        return anchor_at(base_idx)
    next_idx = _next_zero_bit(used, hint[0])
    used.add(next_idx)
    hint[0] = next_idx + HASH_PROBE_STRIDE
    return anchor_at(next_idx)


def anchor_index(source: str) -> int:
    """The table index a line's content asks for, before collision probing.

    The full xxh32 digest spans the table; the reference's ``>> 14`` kept only the top 18
    bits, which confined every anchor to the first 19% of the alphabet.
    """
    return xxh32(source) % anchor_count()


def _line_hashes_pure(content: str):
    lines = split_lines(content)
    hashes = []
    used = set()
    hint = [0]
    cache = {}
    for line in lines:
        c = get_cached(cache, line, hash_source)
        base_idx = anchor_index(c)
        hashes.append(_assign_hash(used, base_idx, hint))
    return hashes


def line_hashes(content: str, path: Optional[str] = None, previous=None, store=None, persist: Optional[bool] = None, dry_run: bool = False):
    """Assign anchors to each line of ``content``.

    With a ``path``, anchors are allocated through the persistent anchor registry so they
    stay stable across edits; without one, a fresh pure assignment is used. ``persist``
    writes the allocation to the hash store; only an explicit ``False`` suppresses it,
    matching the reference's ``options.persist !== false``. ``dry_run`` allocates against a
    copy of the registry, for callers that only need anchors to display (call previews).
    """
    if not path:
        return _line_hashes_pure(content)
    from .. import anchor_registry
    from .. import hash_store as _hash_store

    return anchor_registry.allocate_file_anchors(
        store if store is not None else _hash_store.load_hash_store(),
        path,
        content,
        options={"persist": persist is not False, "previous": previous, "dry_run": dry_run},
    )


class StrippedRow:
    __slots__ = ("text", "kind", "hash")

    def __init__(self, text: str, kind, hash_value):
        self.text = text
        self.kind = kind
        self.hash = hash_value


def strip_row_prefix(line: str) -> StrippedRow:
    bare = HL_BARE_PREFIX_RE.match(line)
    if bare:
        return StrippedRow(line[bare.end() :], "bare", bare.group(1))
    plus = HL_PREFIX_PLUS_RE.match(line)
    if plus:
        return StrippedRow(line[plus.end() :], "plus", None)
    minus = HL_PREFIX_MINUS_RE.match(line)
    if minus:
        return StrippedRow(line[minus.end() :], "minus", None)
    return StrippedRow(line, None, None)
