"""Port of tau-coding-agent/src/config.ts (user config paths) — local subset."""

from __future__ import annotations

import os
from pathlib import Path

APP_NAME = "tau"
APP_TITLE = "τ"
CONFIG_DIR_NAME = ".tau"
VERSION = "0.1"

ENV_AGENT_DIR = f"{APP_NAME.upper()}_CODING_AGENT_DIR"
ENV_SESSION_DIR = f"{APP_NAME.upper()}_CODING_AGENT_SESSION_DIR"


def get_agent_dir() -> str:
    """Agent config directory (e.g. ~/.tau/agent/). Read on demand, never cached."""
    env_dir = os.environ.get(ENV_AGENT_DIR)
    if env_dir:
        return expand_tilde_path(env_dir)
    return get_home_agent_dir()


def uses_default_agent_dir() -> bool:
    from .paths import paths_equal

    return paths_equal(get_agent_dir(), get_home_agent_dir())


def get_home_agent_dir() -> str:
    return os.path.join(os.path.expanduser("~"), CONFIG_DIR_NAME, "agent")


def get_custom_themes_dir() -> str:
    return os.path.join(get_agent_dir(), "themes")


def get_models_path() -> str:
    return os.path.join(get_agent_dir(), "models.json")


def get_auth_path() -> str:
    return os.path.join(get_agent_dir(), "auth.json")


def get_settings_path() -> str:
    return os.path.join(get_agent_dir(), "settings.json")


def get_tools_dir() -> str:
    return os.path.join(get_agent_dir(), "tools")


def get_bin_dir() -> str:
    return os.path.join(get_agent_dir(), "bin")


def get_prompts_dir() -> str:
    return os.path.join(get_agent_dir(), "prompts")


def get_sessions_dir() -> str:
    return os.path.join(get_agent_dir(), "sessions")


def get_debug_log_path() -> str:
    return os.path.join(get_agent_dir(), f"{APP_NAME}-debug.log")


def get_mcp_path() -> str:
    return os.path.join(get_agent_dir(), "mcp.json")


def get_trust_path() -> str:
    return os.path.join(get_agent_dir(), "trust.json")


def get_extensions_dir() -> str:
    return os.path.join(get_agent_dir(), "extensions")

def get_package_dir() -> str | None:
    """Package root containing README.md / docs, or None when unknown.

    Resolved from the installed package location so the repo can live anywhere.
    A directory counts as the package root only when it holds both README.md
    and pyproject.toml, so a wheel install inside site-packages yields None
    instead of some unrelated ancestor directory.
    """
    env_dir = os.environ.get("TAU_PACKAGE_DIR")
    if env_dir:
        return expand_tilde_path(env_dir)
    candidate = os.path.dirname(os.path.abspath(__file__))
    for _ in range(5):
        if os.path.isfile(os.path.join(candidate, "README.md")) and os.path.isfile(
            os.path.join(candidate, "pyproject.toml")
        ):
            return candidate
        parent = os.path.dirname(candidate)
        if parent == candidate:
            break
        candidate = parent
    return None


def get_readme_path() -> str | None:
    pkg = get_package_dir()
    return os.path.join(pkg, "README.md") if pkg else None


def get_docs_path() -> str | None:
    pkg = get_package_dir()
    return os.path.join(pkg, "docs") if pkg else None


def get_examples_path() -> str | None:
    pkg = get_package_dir()
    return os.path.join(pkg, "examples") if pkg else None


def get_changelog_path() -> str | None:
    pkg = get_package_dir()
    return os.path.join(pkg, "CHANGELOG.md") if pkg else None


def get_themes_dir() -> str | None:
    pkg = get_package_dir()
    return os.path.join(pkg, "theme") if pkg else None

def expand_tilde_path(path: str) -> str:
    from .paths import normalize_path

    return normalize_path(path)