"""Port of core/tools/ls.ts."""

from __future__ import annotations

import os

from ...agent_core.agent_loop import AgentTool, AgentToolResult
from ...ai.types import TextContent
from .path_utils import resolve_to_cwd
from .truncate import DEFAULT_MAX_BYTES, format_size, truncate_head

DEFAULT_LIMIT = 500

LS_SCHEMA = {
    "type": "object",
    "properties": {
        "path": {"type": "string", "description": "Directory to list (default: current directory)"},
        "limit": {"type": "number", "description": "Maximum number of entries to return (default: 500)"},
    },
    "required": [],
}

LS_TOOL_SYSTEM_PROMPT_CONTRIBUTION = {
    "snippet": "List directory contents",
    "guidelines": [],
}


def create_ls_tool(cwd: str):
    def execute(tool_call_id, params, signal_=None, on_update=None, ctx=None):
        if signal_ is not None and signal_.aborted:
            raise RuntimeError("Operation aborted")
        path = params.get("path")
        limit = params.get("limit")
        dir_path = resolve_to_cwd(path or ".", (ctx or {}).get("cwd") or cwd)
        effective_limit = max(1, int(limit if limit is not None else DEFAULT_LIMIT))

        if not os.path.exists(dir_path):
            raise ValueError(f"Path not found: {dir_path}")
        if not os.path.isdir(dir_path):
            raise ValueError(f"Not a directory: {dir_path}")

        try:
            entries = os.listdir(dir_path)
        except OSError as error:
            raise ValueError(f"Cannot read directory: {error}")

        entries.sort(key=lambda e: e.lower())

        results: list = []
        entry_limit_reached = False
        for entry in entries:
            if len(results) >= effective_limit:
                entry_limit_reached = True
                break
            full_path = os.path.join(dir_path, entry)
            try:
                is_dir = os.path.isdir(full_path)
            except OSError:
                continue
            results.append(entry + ("/" if is_dir else ""))

        if signal_ is not None and signal_.aborted:
            raise RuntimeError("Operation aborted")

        if not results:
            return AgentToolResult(content=[TextContent(text="(empty directory)")], details=None)

        raw_output = "\n".join(results)
        truncation = truncate_head(raw_output, 2**53 - 1, DEFAULT_MAX_BYTES)
        output = truncation.content
        details = {}
        notices = []
        if entry_limit_reached:
            notices.append(f"{effective_limit} entries limit reached. Use limit={effective_limit * 2} for more")
            details["entryLimitReached"] = effective_limit
        if truncation.truncated:
            notices.append(f"{format_size(DEFAULT_MAX_BYTES)} limit reached")
            details["truncation"] = truncation.to_dict()
        if notices:
            output += f"\n\n[{'. '.join(notices)}]"
        return AgentToolResult(content=[TextContent(text=output)], details=details or None)

    return AgentTool(
        name="ls",
        label="ls",
        description=(
            f"List directory contents. Returns entries sorted alphabetically, with '/' suffix for directories. "
            f"Includes dotfiles. Output is truncated to {DEFAULT_LIMIT} entries or {DEFAULT_MAX_BYTES // 1024}KB "
            f"(whichever is hit first)."
        ),
        parameters=LS_SCHEMA,
        execute=execute,
    )


ls_prompt_snippet = LS_TOOL_SYSTEM_PROMPT_CONTRIBUTION["snippet"]