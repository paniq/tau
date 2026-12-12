"""Port of core/tools/path-utils.ts."""

from __future__ import annotations

import os
import unicodedata

from ..paths import normalize_path, resolve_path

NARROW_NO_BREAK_SPACE = "\u202F"


def _try_macos_screenshot_path(file_path: str) -> str:
    import re

    return re.sub(r" (AM|PM)\.", lambda m: f"{NARROW_NO_BREAK_SPACE}{m.group(1)}.", file_path, flags=re.IGNORECASE)


def _try_nfd_variant(file_path: str) -> str:
    return unicodedata.normalize("NFD", file_path)


def _try_curly_quote_variant(file_path: str) -> str:
    return file_path.replace("'", "\u2019")


def _file_exists(file_path: str) -> bool:
    return os.access(file_path, os.F_OK)


def expand_path(file_path: str) -> str:
    return normalize_path(file_path, normalize_unicode_spaces=True, strip_at_prefix=True)


def path_exists(file_path: str) -> bool:
    return os.access(file_path, os.F_OK)


def resolve_to_cwd(file_path: str, cwd: str) -> str:
    return resolve_path(file_path, cwd, normalize_unicode_spaces=True, strip_at_prefix=True)


def resolve_read_path(file_path: str, cwd: str) -> str:
    resolved = resolve_to_cwd(file_path, cwd)
    if _file_exists(resolved):
        return resolved
    am_pm_variant = _try_macos_screenshot_path(resolved)
    if am_pm_variant != resolved and _file_exists(am_pm_variant):
        return am_pm_variant
    nfd_variant = _try_nfd_variant(resolved)
    if nfd_variant != resolved and _file_exists(nfd_variant):
        return nfd_variant
    curly_variant = _try_curly_quote_variant(resolved)
    if curly_variant != resolved and _file_exists(curly_variant):
        return curly_variant
    nfd_curly_variant = _try_curly_quote_variant(nfd_variant)
    if nfd_curly_variant != resolved and _file_exists(nfd_curly_variant):
        return nfd_curly_variant
    return resolved