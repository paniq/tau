"""Port of src/hashline/alphabet.ts — the anchor alphabet table.

Anchors are 5-character lowercase strings. The full table (index -> anchor) is a single
string of ``ANCHOR_COUNT * 5`` characters loaded from ``anchor-table.json`` (copied from
the original extension). Loaded lazily and cached.
"""

from __future__ import annotations

import json
import os
import re

HASH_LEN = 5
_LETTERS = "A-Za-z"

ALPH_RE = re.compile(rf"^[{_LETTERS}]+$")
HASH_CLASS = f"[a-z]{{{HASH_LEN}}}"
HASH_RUN = f"[{_LETTERS}]{{{HASH_LEN},{HASH_LEN + 1}}}"
HASH_RE = re.compile(rf"^{HASH_CLASS}$")

_TABLE: str | None = None
_ANCHOR_COUNT: int | None = None


def _load_table() -> str:
    global _TABLE, _ANCHOR_COUNT
    if _TABLE is None:
        path = os.path.join(os.path.dirname(__file__), "anchor-table.json")
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        raw = data.get("anchors")
        if not isinstance(raw, str) or len(raw) == 0 or len(raw) % HASH_LEN != 0:
            raise ValueError("[E_REGISTRY] Anchor table is missing or corrupt; reinstall hashline-edit-pro.")
        _TABLE = raw
        _ANCHOR_COUNT = len(raw) // HASH_LEN
    return _TABLE


def anchor_count() -> int:
    _load_table()
    return _ANCHOR_COUNT


def anchor_at(idx: int) -> str:
    table = _load_table()
    return table[idx * HASH_LEN : idx * HASH_LEN + HASH_LEN]


def is_valid_anchor(text: str) -> bool:
    return len(text) == HASH_LEN and ALPH_RE.match(text) is not None
