"""Port of src/paths.ts — state/config paths for the Python port.

The Python build keeps its own state directory (no compatibility with the node build's
hash-store/undo state). Override with ``TAU_HASHLINE_DIR`` (must be absolute).
"""

from __future__ import annotations

import os
from pathlib import Path

ENV_DIR = "TAU_HASHLINE_DIR"
STATE_DIR_NAME = "tau-hashline-edit-pro"


def _home_base() -> str:
    env_home = os.environ.get("HOME")
    if env_home:
        return env_home
    return os.path.expanduser("~")


def _config_base() -> str:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return xdg
    return os.path.join(_home_base(), ".config")


def config_dir() -> str:
    override = os.environ.get(ENV_DIR)
    if override:
        if not os.path.isabs(override):
            raise ValueError(f"[E_CONFIG] {ENV_DIR} must be an absolute path")
        return override
    return os.path.join(_config_base(), STATE_DIR_NAME)


def config_path() -> str:
    return os.path.join(config_dir(), "config.json")


def hash_store_path() -> str:
    return os.path.join(config_dir(), "hash-store.sqlite")


def session_claims_dir() -> str:
    return os.path.join(config_dir(), "sessions")


def hash_store_dir() -> str:
    return os.path.dirname(hash_store_path())


def _expand(file_path: str) -> str:
    home = _home_base()
    if file_path == "~":
        return home
    if file_path.startswith("~/"):
        return home + file_path[1:]
    return file_path


def to_cwd(file_path: str, cwd: str) -> str:
    expanded = _expand(file_path)
    return expanded if os.path.isabs(expanded) else os.path.realpath(os.path.join(cwd, expanded))


def _path_depth(path: str) -> int:
    # Number of path components below the root.
    parts = [p for p in path.split(os.sep) if p]
    return len(parts)


def _climbs_to_root(cwd: str, relative_path: str) -> bool:
    climbs = 0
    for part in relative_path.split("/"):
        if part != "..":
            break
        climbs += 1
    return climbs > 0 and climbs >= _path_depth(os.path.realpath(cwd))


def to_display_path(cwd: str, absolute_path: str, fallback=None) -> str:
    try:
        rel = os.path.relpath(absolute_path, cwd).replace(os.sep, "/")
    except ValueError:
        return fallback if fallback is not None else absolute_path
    if rel == "" or rel == "." or _climbs_to_root(cwd, rel):
        return fallback if fallback is not None else absolute_path
    return rel


def ensure_dirs() -> None:
    os.makedirs(config_dir(), exist_ok=True)
    os.makedirs(session_claims_dir(), exist_ok=True)
