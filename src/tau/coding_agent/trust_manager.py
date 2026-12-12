"""Port of core/trust-manager.ts (the subset the TUI needs): project trust
decisions gate project-local skills/extensions, and /trust edits the store."""

from __future__ import annotations

import json
import os
from typing import Optional

from .config import get_trust_path

TRUST_REQUIRING_PROJECT_CONFIG_RESOURCES = (
    "settings.json",
    "mcp.json",
    "extensions",
    "skills",
    "prompts",
    "themes",
    "SYSTEM.md",
    "APPEND_SYSTEM.md",
)


def _read_trust_store() -> dict:
    try:
        with open(get_trust_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def get_entry(cwd: str) -> Optional[bool]:
    return _read_trust_store().get(os.path.realpath(cwd))


def is_project_trusted(cwd: str) -> bool:
    return get_entry(cwd) is True


def set_entries(updates) -> None:
    store = _read_trust_store()
    for path, decision in updates:
        if decision is None:
            store.pop(path, None)
        else:
            store[path] = decision
    try:
        with open(get_trust_path(), "w", encoding="utf-8") as f:
            json.dump(store, f, indent=2)
    except OSError:
        pass


def has_trust_requiring_project_resources(cwd: str) -> bool:
    config_dir = os.path.join(cwd, ".tau")
    for entry in TRUST_REQUIRING_PROJECT_CONFIG_RESOURCES:
        if os.path.exists(os.path.join(config_dir, entry)):
            return True
    return os.path.exists(os.path.join(cwd, ".agents", "skills"))