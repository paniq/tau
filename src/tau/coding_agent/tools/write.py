"""Port of core/tools/write.ts."""

from __future__ import annotations

import os

from ...agent_core.agent_loop import AgentTool, AgentToolResult
from ...ai.types import TextContent
from .path_utils import resolve_to_cwd
from .read import _mutation_queue

WRITE_TOOL_SYSTEM_PROMPT_CONTRIBUTION = {
    "snippet": "Create or overwrite files",
    "guidelines": ["Use write only for new files or complete rewrites."],
}

WRITE_SCHEMA = {
    "type": "object",
    "properties": {
        "path": {"type": "string", "description": "Path to the file to write (relative or absolute)"},
        "content": {"type": "string", "description": "Content to write to the file"},
    },
    "required": ["path", "content"],
}


def create_write_tool(cwd: str):
    def execute(tool_call_id, params, signal=None, on_update=None, ctx=None):
        absolute_path = resolve_to_cwd(params["path"], (ctx or {}).get("cwd") or cwd)
        path = params["path"]
        content = params["content"]

        def do_write():
            if signal is not None and signal.aborted:
                raise RuntimeError("Operation aborted")
            directory = os.path.dirname(absolute_path)
            os.makedirs(directory, exist_ok=True)
            if signal is not None and signal.aborted:
                raise RuntimeError("Operation aborted")
            with open(absolute_path, "w", encoding="utf-8") as f:
                f.write(content)
            if signal is not None and signal.aborted:
                raise RuntimeError("Operation aborted")
            return AgentToolResult(content=[TextContent(text=f"Successfully wrote to {path}")], details=None)

        return _mutation_queue.run(absolute_path, do_write)

    return AgentTool(
        name="write",
        label="write",
        description=(
            "Write content to a file. Creates the file if it doesn't exist, overwrites if it does. "
            "Automatically creates parent directories."
        ),
        parameters=WRITE_SCHEMA,
        execute=execute,
    )


write_prompt_snippet = WRITE_TOOL_SYSTEM_PROMPT_CONTRIBUTION["snippet"]
write_prompt_guidelines = WRITE_TOOL_SYSTEM_PROMPT_CONTRIBUTION["guidelines"]