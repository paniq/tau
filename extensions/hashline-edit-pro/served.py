"""Port of src/served.ts — track which anchors a read/edit has served for a file."""

from __future__ import annotations

import re

from .hashline.alphabet import HASH_CLASS
from .hashline.hash import line_checksum
from . import anchor_registry

SERVED_DIFF_ROW_RE = re.compile(rf"^[+ ]({HASH_CLASS})│")


def served_hashes_from_diff(diff: str):
    hashes = []
    for line in diff.split("\n"):
        match = SERVED_DIFF_ROW_RE.match(line)
        if match:
            hashes.append(match.group(1))
    return hashes


def build_served_map(file_hashes, file_lines, wanted_hashes):
    index = {}
    for i, h in enumerate(file_hashes):
        index.setdefault(h, i)
    entries = []
    for h in wanted_hashes:
        idx = index.get(h)
        if idx is not None:
            entries.append((h, line_checksum(file_lines[idx])))
    return entries


def serve_rows(path, file_hashes, file_lines, wanted_hashes):
    anchor_registry.mark_served(path, build_served_map(file_hashes, file_lines, wanted_hashes), set(file_hashes))
