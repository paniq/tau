"""Port of core/tools/find.ts."""

from __future__ import annotations

import os
import subprocess

from ...agent_core.agent_loop import AgentTool, AgentToolResult
from ...ai.types import TextContent
from ..tools_manager import ensure_tool
from .path_utils import path_exists, resolve_to_cwd
from .truncate import DEFAULT_MAX_BYTES, format_size, truncate_head

DEFAULT_LIMIT = 1000

FIND_SCHEMA = {
    "type": "object",
    "properties": {
        "pattern": {
            "type": "string",
            "description": "Glob pattern relative to the search directory, e.g. 'src/**/*.ts'. Without '/', e.g. '*.ts', it matches file names at any depth",
        },
        "path": {"type": "string", "description": "Directory to search in (default: current directory)"},
        "limit": {"type": "number", "description": "Maximum number of results (default: 1000)"},
    },
    "required": ["pattern"],
}

FIND_TOOL_SYSTEM_PROMPT_CONTRIBUTION = {
    "snippet": "Find files by glob pattern (respects .gitignore)",
    "guidelines": [],
}


def relativize_find_result_path(result_path: str, search_path: str) -> str:
    had_trailing_separator = result_path.endswith(os.sep)
    relative_path = os.path.relpath(result_path, search_path) if os.path.isabs(result_path) else result_path
    posix_path = relative_path.replace(os.sep, "/")
    if had_trailing_separator and not posix_path.endswith("/"):
        posix_path += "/"
    return posix_path


def create_find_tool(cwd: str):
    def execute(tool_call_id, params, signal_=None, on_update=None, ctx=None):
        if signal_ is not None and signal_.aborted:
            raise RuntimeError("Operation aborted")
        pattern = params["pattern"]
        search_dir = params.get("path")
        limit = params.get("limit")
        search_path = resolve_to_cwd(search_dir or ".", (ctx or {}).get("cwd") or cwd)
        effective_limit = max(1, int(limit if limit is not None else DEFAULT_LIMIT))

        fd_path = ensure_tool("fd")
        if signal_ is not None and signal_.aborted:
            raise RuntimeError("Operation aborted")
        if not fd_path:
            raise ValueError("fd is not available and could not be downloaded")

        args = ["--color=never", "--hidden"]
        inside_git_repo = False
        current = search_path
        while True:
            if os.path.exists(os.path.join(current, ".git")):
                inside_git_repo = True
                break
            parent = os.path.dirname(current)
            if parent == current:
                break
            current = parent
        if not inside_git_repo:
            args.append("--no-require-git")

        import re

        effective_pattern = re.sub(r"^(?:\.\/)+", "", pattern)
        is_path_pattern = "/" in effective_pattern
        ignore_case = effective_pattern == effective_pattern.lower()
        is_relative_path_pattern = is_path_pattern and not os.path.isabs(effective_pattern)
        if is_path_pattern:
            args.extend(["--glob", "--max-results", str(effective_limit + 1), "--full-path"])
        else:
            args.extend(["--glob", "--max-results", str(effective_limit + 1)])
        if is_relative_path_pattern:
            escaped_root = re.sub(r"/+$", "", search_path)
            escaped_root = re.sub(r"[\\*?[\]{}]", lambda m: "\\" + m.group(0), escaped_root)
            effective_pattern = f"{escaped_root}/{effective_pattern}"
            if ignore_case:
                args.append("--ignore-case")
        args.extend(["--", effective_pattern, search_path])

        if signal_ is not None and signal_.aborted:
            return AgentToolResult(content=[], details=None)
        try:
            child = subprocess.Popen(
                [fd_path, *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE
            )
        except OSError as error:
            raise ValueError(f"Failed to run fd: {error}")

        stored_results: list = []
        result_count = 0
        output_bytes = 0
        result_limit_reached = False
        stderr_text = ""

        def on_abort():
            try:
                child.kill()
            except OSError:
                pass

        if signal_ is not None:
            signal_.addEventListener(on_abort)

        try:
            for raw_line in child.stdout:
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r").strip()
                if not line:
                    continue
                result = relativize_find_result_path(line, search_path)
                if result_count == effective_limit:
                    result_limit_reached = True
                    continue
                result_count += 1
                if output_bytes - 1 <= DEFAULT_MAX_BYTES:
                    stored_results.append(result)
                output_bytes += len(result.encode("utf-8")) + 1
            stderr_text = child.stderr.read().decode("utf-8", errors="replace") if child.stderr else ""
            code = child.wait()
        finally:
            if signal_ is not None:
                signal_.removeEventListener(on_abort)
            try:
                child.stdout.close()
                child.stderr.close()
            except OSError:
                pass

        if signal_ is not None and signal_.aborted:
            raise RuntimeError("Operation aborted")
        if code != 0 and result_count == 0:
            raise ValueError(stderr_text.strip() or f"fd exited with code {code}")
        if result_count == 0:
            return AgentToolResult(content=[TextContent(text="No files found matching pattern")], details=None)

        truncation = truncate_head("\n".join(stored_results), 2**53 - 1, DEFAULT_MAX_BYTES)
        truncation.total_lines = result_count
        truncation.total_bytes = output_bytes - 1
        result_output = truncation.content
        details = {}
        notices = []
        if result_limit_reached:
            notices.append(
                f"{effective_limit} results limit reached. Use limit={effective_limit * 2} for more, or refine pattern"
            )
            details["resultLimitReached"] = effective_limit
        if truncation.truncated:
            notices.append(f"{format_size(DEFAULT_MAX_BYTES)} limit reached")
            details["truncation"] = truncation.to_dict()
        if notices:
            result_output += f"\n\n[{'. '.join(notices)}]"
        return AgentToolResult(content=[TextContent(text=result_output)], details=details or None)

    return AgentTool(
        name="find",
        label="find",
        description=(
            f"Search for files by glob pattern. Returns matching file paths relative to the search directory. "
            f"Respects .gitignore. Output is truncated to {DEFAULT_LIMIT} results or {DEFAULT_MAX_BYTES // 1024}KB "
            f"(whichever is hit first)."
        ),
        parameters=FIND_SCHEMA,
        execute=execute,
    )


find_prompt_snippet = FIND_TOOL_SYSTEM_PROMPT_CONTRIBUTION["snippet"]