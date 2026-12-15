"""Port of core/tools/grep.ts."""

from __future__ import annotations

import json
import os
import subprocess
import threading

from ...agent_core.agent_loop import AgentTool, AgentToolResult
from ...ai.types import TextContent
from ..tools_manager import ensure_tool
from .path_utils import resolve_to_cwd
from .truncate import DEFAULT_MAX_BYTES, GREP_MAX_LINE_LENGTH, format_size, truncate_head, truncate_line

DEFAULT_LIMIT = 100
# How much of ripgrep's stderr to keep for the error message. The pipe is drained
# either way; only the retained text is capped.
STDERR_CAPTURE_LIMIT = 64 * 1024

GREP_SCHEMA = {
    "type": "object",
    "properties": {
        "pattern": {"type": "string", "description": "Search pattern (regex or literal string)"},
        "path": {"type": "string", "description": "Directory or file to search (default: current directory)"},
        "glob": {
            "type": "string",
            "description": "Filter files by glob pattern relative to path, e.g. 'src/**/*.ts'. Without '/', e.g. '*.ts', it matches file names at any depth",
        },
        "ignoreCase": {"type": "boolean", "description": "Case-insensitive search (default: false)"},
        "literal": {"type": "boolean", "description": "Treat pattern as literal string instead of regex (default: false)"},
        "context": {"type": "number", "description": "Number of lines to show before and after each match (default: 0)"},
        "limit": {"type": "number", "description": "Maximum number of matches to return (default: 100)"},
    },
    "required": ["pattern"],
}

GREP_TOOL_SYSTEM_PROMPT_CONTRIBUTION = {
    "snippet": "Search file contents for patterns (respects .gitignore)",
    "guidelines": [],
}


def _decode_rg_text(data) -> str:
    if not isinstance(data, dict):
        return ""
    if isinstance(data.get("text"), str):
        return data["text"]
    if isinstance(data.get("bytes"), str):
        import base64

        return base64.b64decode(data["bytes"]).decode("utf-8", errors="replace")
    return ""


def create_grep_tool(cwd: str):
    def execute(tool_call_id, params, signal_=None, on_update=None, ctx=None):
        if signal_ is not None and signal_.aborted:
            raise RuntimeError("Operation aborted")
        rg_path = ensure_tool("rg")
        if not rg_path:
            raise ValueError("ripgrep (rg) is not available and could not be downloaded")

        pattern = params["pattern"]
        search_dir = params.get("path")
        glob = params.get("glob")
        ignore_case = params.get("ignoreCase")
        literal = params.get("literal")
        context = params.get("context")
        limit = params.get("limit")

        search_path = resolve_to_cwd(search_dir or ".", (ctx or {}).get("cwd") or cwd)
        if not os.path.exists(search_path):
            raise ValueError(f"Path not found: {search_path}")
        is_directory = os.path.isdir(search_path)

        context_value = min(int(context), 2**53) if context and context > 0 else 0
        effective_limit = max(1, int(limit if limit is not None else DEFAULT_LIMIT))

        def format_path(file_path: str) -> str:
            if is_directory:
                relative = os.path.relpath(os.path.join(search_path, file_path), search_path)
                if relative and not relative.startswith(".."):
                    return relative.replace(os.sep, "/")
            return os.path.basename(file_path)

        args = ["--no-config", "--json", "--line-number", "--color=never", "--hidden"]
        if ignore_case:
            args.append("--ignore-case")
        if literal:
            args.append("--fixed-strings")
        if glob:
            import re

            args.extend(["--glob", re.sub(r"^(!?)(?:\.\/)+", r"\1", glob)])
        if context_value > 0:
            args.extend(["--context", str(context_value)])
        args.extend(["--", pattern, "." if is_directory else search_path])

        try:
            child = subprocess.Popen(
                [rg_path, *args],
                cwd=search_path if is_directory else None,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError as error:
            raise ValueError(f"Failed to run ripgrep: {error}")

        match_count = 0
        match_limit_reached = False
        lines_truncated = False
        output_lines: list = []
        output_bytes = 0
        output_line_count = 0
        last_file = None
        limit_hit = False
        trailing_context_end = 0
        done = False
        stderr_text = ""

        def push_line(file_path: str, line_number: int, line_text: str, is_match: bool):
            nonlocal last_file, lines_truncated, output_bytes, output_line_count
            last_file = file_path
            relative_path = format_path(file_path)
            sanitized = line_text
            if sanitized.endswith("\n"):
                sanitized = sanitized[:-1]
                if sanitized.endswith("\r"):
                    sanitized = sanitized[:-1]
            elif sanitized.endswith("\r"):
                sanitized = sanitized[:-1]
            truncated = truncate_line(sanitized)
            if truncated["wasTruncated"]:
                lines_truncated = True
            line = (
                f"{relative_path}:{line_number}: {truncated['text']}"
                if is_match
                else f"{relative_path}-{line_number}- {truncated['text']}"
            )
            if output_bytes - 1 <= DEFAULT_MAX_BYTES:
                output_lines.append(line)
            output_bytes += len(line.encode("utf-8")) + 1
            output_line_count += 1

        def on_abort():
            nonlocal done
            done = True
            try:
                child.kill()
            except OSError:
                pass

        if signal_ is not None:
            signal_.addEventListener(on_abort)

        # ripgrep reports every file it cannot read on stderr, one line each. Enough of
        # them fill the pipe buffer, and a child blocked on stderr never closes stdout,
        # so the two sides deadlock unless stderr is pumped while stdout is read.
        stderr_chunks: list = []
        stderr_bytes = 0

        def drain_stderr():
            nonlocal stderr_bytes
            try:
                while True:
                    chunk = child.stderr.read()
                    if not chunk:
                        break
                    if stderr_bytes < STDERR_CAPTURE_LIMIT:
                        stderr_chunks.append(chunk)
                        stderr_bytes += len(chunk)
            except (OSError, ValueError):
                pass

        stderr_thread = threading.Thread(target=drain_stderr, daemon=True)
        stderr_thread.start()

        try:
            for raw_line in child.stdout:
                if done:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                is_match = event.get("type") == "match"
                if event.get("type") not in ("match", "context"):
                    continue
                data = event.get("data") or {}
                file_path = _decode_rg_text(data.get("path"))
                line_number = data.get("line_number")
                if not file_path or not isinstance(line_number, int):
                    continue
                line_text = _decode_rg_text(data.get("lines"))
                if not limit_hit:
                    push_line(file_path, line_number, line_text, is_match)
                    if not is_match:
                        continue
                    match_count += 1
                    if match_count >= effective_limit:
                        limit_hit = True
                        trailing_context_end = line_number + context_value
                    continue
                in_window = file_path == last_file and line_number <= trailing_context_end
                if in_window:
                    push_line(file_path, line_number, line_text, False)
                if is_match:
                    match_limit_reached = True
                if match_limit_reached and not (in_window and line_number < trailing_context_end):
                    done = True
                    try:
                        child.kill()
                    except OSError:
                        pass
                    break
            code = child.wait()
        except BaseException:
            # Never leave ripgrep running against closed pipes.
            done = True
            try:
                child.kill()
            except OSError:
                pass
            raise
        finally:
            if signal_ is not None:
                signal_.removeEventListener(on_abort)
            stderr_thread.join(timeout=2)
            for pipe in (child.stdout, child.stderr):
                try:
                    pipe.close()
                except OSError:
                    pass

        stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace")
        if signal_ is not None and signal_.aborted:
            raise RuntimeError("Operation aborted")
        if code != 0 and code != 1 and not done:
            raise ValueError(stderr_text.strip() or f"ripgrep exited with code {code}")

        if match_count == 0:
            return AgentToolResult(content=[TextContent(text="No matches found")], details=None)

        raw_output = "\n".join(output_lines)
        truncation = truncate_head(raw_output, 2**53 - 1, DEFAULT_MAX_BYTES)
        truncation.total_lines = output_line_count
        truncation.total_bytes = output_bytes - 1
        output = truncation.content
        details = {}
        notices = []
        if match_limit_reached:
            notices.append(f"{effective_limit} matches limit reached. Use limit={effective_limit * 2} for more, or refine pattern")
            details["matchLimitReached"] = effective_limit
        if truncation.truncated:
            notices.append(f"{format_size(DEFAULT_MAX_BYTES)} limit reached")
            details["truncation"] = truncation.to_dict()
        if lines_truncated:
            notices.append(f"Some lines truncated to {GREP_MAX_LINE_LENGTH} chars. Use read tool to see full lines")
            details["linesTruncated"] = True
        if notices:
            output += f"\n\n[{'. '.join(notices)}]"
        return AgentToolResult(content=[TextContent(text=output)], details=details or None)

    return AgentTool(
        name="grep",
        label="grep",
        description=(
            f"Search file contents for a pattern. Returns matching lines with file paths and line numbers. "
            f"Respects .gitignore. Output is truncated to {DEFAULT_LIMIT} matches or {DEFAULT_MAX_BYTES // 1024}KB "
            f"(whichever is hit first). Long lines are truncated to {GREP_MAX_LINE_LENGTH} chars."
        ),
        parameters=GREP_SCHEMA,
        execute=execute,
    )


grep_prompt_snippet = GREP_TOOL_SYSTEM_PROMPT_CONTRIBUTION["snippet"]