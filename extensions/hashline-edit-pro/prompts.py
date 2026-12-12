"""Port of src/prompts.ts — load tool description/snippet/guideline markdown.

The tool-prompts/*.md files live next to this package (copied from the original
extension, see CREDITS.md). ``loadP`` returns a trimmed file; ``load_guidelines``
parses the "- " bullet lines and pairs them with registered guideline ids.
"""

from __future__ import annotations

import os
import sys

_PROMPTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tool-prompts")

GUIDELINE_IDS_BY_NAME = {
    "read-guidelines.md": ["read-reread", "read-outline", "read-match-served"],
    "replace-guidelines.md": ["replace-disjoint", "replace-deletion", "replace-single-line"],
    "replace-match-guidelines.md": [
        "replace-match-fragment",
        "replace-match-wide-range",
        "replace-match-whole-range",
        "replace-match-isolated",
    ],
    "insert-guidelines.md": ["insert-blank-edges"],
    "copy-guidelines.md": ["copy-single-anchor"],
    "move-guidelines.md": ["move-same-place"],
    "transfer-guidelines.md": [
        "transfer-boundary-serving",
        "transfer-same-file",
        "transfer-cross-file",
        "transfer-batch-move",
    ],
    "grep-guidelines.md": ["grep-literal"],
    "undo-last-change-guidelines.md": ["undo-single-level", "undo-write-clears", "undo-cross-file-move"],
}


def _resolve(relative_path: str) -> str:
    # relative paths look like "../tool-prompts/read.md"; resolve against the package root.
    name = relative_path.split("/")[-1]
    return os.path.join(_PROMPTS_DIR, name)


def load_p(relative_path: str) -> str:
    with open(_resolve(relative_path), "r", encoding="utf-8") as f:
        return f.read().strip()


def load_guide(relative_path: str):
    try:
        with open(_resolve(relative_path), "r", encoding="utf-8") as f:
            raw = f.read()
    except FileNotFoundError:
        return []
    lines = [line.strip() for line in raw.split("\n")]
    return [line[2:] for line in lines if line.startswith("- ")]


def load_guidelines(relative_path: str):
    name = relative_path.split("/")[-1]
    ids = GUIDELINE_IDS_BY_NAME.get(name)
    if ids is None:
        raise ValueError(f"[E_REGISTRY] No guideline ids are registered for {relative_path}.")
    texts = load_guide(relative_path)
    if not texts:
        return []
    return [{"id": ids[i], "text": texts[i]} for i in range(min(len(ids), len(texts)))]
