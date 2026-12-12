"""Port of utils/tools-manager.ts (local subset): managed binary resolution."""

from __future__ import annotations

import os
import shutil

from .config import get_bin_dir

TOOLS = {
    "fd": {"name": "fd", "binary_name": "fd", "system_binary_names": ["fdfind", "fd"]},
    "rg": {"name": "ripgrep", "binary_name": "rg", "system_binary_names": ["rg"]},
}


def get_tool_path(tool: str):
    config = TOOLS.get(tool)
    if not config:
        return None
    local_path = os.path.join(get_bin_dir(), config["binary_name"])
    if os.path.exists(local_path):
        return local_path
    for system_binary_name in config["system_binary_names"]:
        if shutil.which(system_binary_name):
            return system_binary_name
    return None


def ensure_tool(tool: str):
    """Port of ensureTool: resolves the binary or returns None (download support omitted)."""
    return get_tool_path(tool)