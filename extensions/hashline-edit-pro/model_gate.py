"""Port of src/model-gate.ts — model matching for the disable-on-models gate.

A model is "disabled" when any of the configured ``disableOnModels`` globs matches
one of its labels (its bare id, ``provider/id``, or its api). The gate uses this to
fall back to the built-in vanilla read/grep and drop the anchored edit tools on
models the user marked as unable to handle the anchor protocol.
"""

from __future__ import annotations

import re

ANCHOR_TOOL_NAMES = (
    "read",
    "outline",
    "replace",
    "replace_match",
    "insert",
    "copy",
    "move",
    "grep",
    "undo_last_change",
)

_GLOB_CACHE_LIMIT = 64
_regex_cache: dict = {}
_ESCAPE_CHARS = ".*+?^${}()|[]\\"


def _glob_regex_for(glob: str):
    cached = _regex_cache.get(glob)
    if cached is not None:
        return cached
    source = "^"
    for char in glob:
        if char == "*":
            source += ".*"
        elif char == "?":
            source += "."
        elif char in _ESCAPE_CHARS:
            source += "\\" + char
        else:
            source += char
    regex = re.compile(source + "$", re.IGNORECASE)
    if len(_regex_cache) >= _GLOB_CACHE_LIMIT:
        oldest = next(iter(_regex_cache))
        del _regex_cache[oldest]
    _regex_cache[glob] = regex
    return regex


def _model_field(model, name):
    if model is None:
        return None
    if isinstance(model, dict):
        return model.get(name)
    return getattr(model, name, None)


def model_labels(model) -> list:
    labels: list = []
    model_id = _model_field(model, "id")
    if isinstance(model_id, str) and model_id:
        labels.append(model_id)
        provider = _model_field(model, "provider")
        if isinstance(provider, str) and provider:
            labels.append(f"{provider}/{model_id}")
    api = _model_field(model, "api")
    if isinstance(api, str) and api:
        labels.append(api)
    return labels


def model_disabled(model, globs) -> bool:
    if model is None or not globs:
        return False
    labels = model_labels(model)
    if not labels:
        return False
    return any(
        any(_glob_regex_for(glob).match(label) for label in labels)
        for glob in globs
    )
