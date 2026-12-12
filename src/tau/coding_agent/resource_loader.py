"""Port of core/resource-loader.ts (context files subset)."""

from __future__ import annotations

import os

from .config import get_agent_dir
from .paths import resolve_path

CONTEXT_FILE_CANDIDATES = ["AGENTS.override.md", "AGENTS.md", "AGENTS.MD", "CLAUDE.md", "CLAUDE.MD"]


def _strip_bom(content: str) -> str:
    return content[1:] if content.startswith("\ufeff") else content


def _load_context_file_from_dir(directory: str):
    for filename in CONTEXT_FILE_CANDIDATES:
        file_path = os.path.join(directory, filename)
        if os.path.isfile(file_path):
            try:
                with open(file_path, "r", encoding="utf-8") as f:
                    return {"path": file_path, "content": _strip_bom(f.read())}
            except OSError as error:
                import sys

                print(f"Warning: Could not read {file_path}: {error}", file=sys.stderr)
    return None


def load_project_context_files(cwd: str, agent_dir: str | None = None) -> list:
    """Port of loadProjectContextFiles: global context file plus ancestor context files.

    The linked-worktree shadowing rule is omitted; behavior matches for ordinary repos.
    """
    resolved_cwd = resolve_path(cwd)
    resolved_agent_dir = resolve_path(agent_dir if agent_dir is not None else get_agent_dir())

    context_files = []
    seen_paths = set()

    global_context = _load_context_file_from_dir(resolved_agent_dir)
    if global_context:
        context_files.append(global_context)
        seen_paths.add(global_context["path"])

    ancestor_context_files = []
    current_dir = resolved_cwd
    while True:
        context_file = _load_context_file_from_dir(current_dir)
        if context_file and context_file["path"] not in seen_paths:
            ancestor_context_files.insert(0, context_file)
            seen_paths.add(context_file["path"])
        parent_dir = os.path.dirname(current_dir)
        if parent_dir == current_dir:
            break
        current_dir = parent_dir

    context_files.extend(ancestor_context_files)
    return context_files