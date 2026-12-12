"""Port of tau-coding-agent/src/utils/paths.ts (POSIX subset)."""

from __future__ import annotations

import os
import re

UNICODE_SPACES = re.compile(r"[\u00a0\u2000-\u200a\u202f\u205f\u3000]")


def canonicalize_path(path: str) -> str:
    try:
        return os.path.realpath(path)
    except OSError:
        return path


def get_path_comparison_key(path: str) -> str:
    return os.path.normpath(os.path.abspath(os.path.expanduser(path)))


def paths_equal(left: str, right: str) -> bool:
    return get_path_comparison_key(left) == get_path_comparison_key(right)


def is_path_within(parent: str, child: str) -> bool:
    parent_key = get_path_comparison_key(parent)
    child_key = get_path_comparison_key(child)
    if child_key == parent_key:
        return True
    return child_key.startswith(parent_key if parent_key.endswith(os.sep) else parent_key + os.sep)


def shorten_home_path(path: str, home_dir: str | None = None) -> str:
    home_dir = home_dir or os.path.expanduser("~")
    if not home_dir or not os.path.isabs(path) or not is_path_within(home_dir, path):
        return path
    relative_path = os.path.relpath(path, home_dir)
    return f"~/{relative_path}" if relative_path else "~"


def normalize_path(input: str, trim: bool = False, normalize_unicode_spaces: bool = False,
                    strip_at_prefix: bool = False, expand_tilde: bool = True) -> str:
    normalized = input.strip() if trim else input
    if normalize_unicode_spaces:
        normalized = UNICODE_SPACES.sub(" ", normalized)
    if strip_at_prefix and normalized.startswith("@"):
        normalized = normalized[1:]
    if expand_tilde:
        home = os.path.expanduser("~")
        if normalized == "~":
            return home
        if normalized.startswith("~/"):
            return os.path.join(home, normalized[2:])
    if normalized.startswith("file://"):
        from urllib.parse import urlparse
        from urllib.request import url2pathname

        return url2pathname(urlparse(normalized).path)
    return normalized


def resolve_path(input: str, base_dir: str | None = None, **options) -> str:
    base_dir = base_dir if base_dir is not None else os.getcwd()
    normalized = normalize_path(input, **options)
    normalized_base = normalize_path(base_dir)
    if os.path.isabs(normalized):
        return os.path.normpath(normalized)
    return os.path.normpath(os.path.join(normalized_base, normalized))


def get_cwd_relative_path(file_path: str, cwd: str):
    resolved_cwd = resolve_path(cwd)
    resolved = resolve_path(file_path, resolved_cwd)
    relative_path = os.path.relpath(resolved, resolved_cwd)
    is_inside = (
        relative_path == ""
        or (relative_path != ".." and not relative_path.startswith(".." + os.sep) and not os.path.isabs(relative_path))
    )
    return (relative_path or ".") if is_inside else None


def format_path_relative_to_cwd_or_absolute(file_path: str, cwd: str) -> str:
    absolute = resolve_path(file_path, cwd)
    return (get_cwd_relative_path(absolute, cwd) or absolute).replace(os.sep, "/")


def is_local_path(value: str) -> bool:
    trimmed = value.strip()
    for prefix in ("npm:", "git:", "github:", "http:", "https:", "ssh:", "builtin:"):
        if trimmed.startswith(prefix):
            return False
    return True