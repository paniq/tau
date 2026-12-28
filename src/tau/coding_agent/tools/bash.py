"""Port of core/tools/bash.ts (local POSIX shell backend)."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time

from ...agent_core.agent_loop import AgentTool, AgentToolResult
from ...ai.event_stream import AbortError
from ...ai.types import TextContent
from ..shell_utils import (
    get_shell_config,
    get_shell_env,
    kill_process_tree,
    track_detached_child_pid,
    untrack_detached_child_pid,
)
from .output_accumulator import OutputAccumulator
from .truncate import DEFAULT_MAX_BYTES, DEFAULT_MAX_LINES, format_size

MAX_TIMEOUT_MS = 2_147_483_647
STRUCTURED_OUTPUT_MAX_BYTES = 1024 * 1024
MAX_TIMEOUT_SECONDS = MAX_TIMEOUT_MS / 1000
BASH_UPDATE_THROTTLE_MS = 100
EXIT_STDIO_GRACE_MS = 100

BASH_SCHEMA = {
    "type": "object",
    "properties": {
        "command": {"type": "string", "description": "Shell command to execute"},
        "timeout": {"type": "number", "description": "Timeout in seconds (optional, no default timeout)"},
    },
    "required": ["command"],
}

BASH_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "output": {"type": "string", "description": "Combined stdout and stderr, possibly truncated"},
        "truncated": {"type": "boolean"},
        "full_output_path": {"type": "string", "description": "Full output, when truncated"},
        "full_output_error": {"type": "string", "description": "Why the full output could not be saved, when truncated and saving failed"},
        "exit_code": {"type": "number"},
        "wall_time_seconds": {"type": "number"},
    },
    "required": ["output", "truncated", "exit_code", "wall_time_seconds"],
}

BASH_TOOL_SYSTEM_PROMPT_CONTRIBUTION = {
    "snippet": "Execute bash commands (ls, grep, find, etc.)",
    "guidelines": ["You can inspect TAU_* environment variables for current model and session details."],
}


class ShellTimeoutError(Exception):
    def __init__(self, timeout, shell_exit=None):
        super().__init__(f"timeout:{timeout}")
        self.shell_exit = shell_exit


def _resolve_timeout_ms(timeout):
    if timeout is None:
        return None
    if not (timeout == timeout) or timeout <= 0:  # NaN check
        raise ValueError("Invalid timeout: must be a finite number of seconds")
    timeout_ms = timeout * 1000
    if timeout_ms > MAX_TIMEOUT_MS:
        raise ValueError(f"Invalid timeout: maximum is {MAX_TIMEOUT_SECONDS} seconds")
    return timeout_ms


def _resolve_spawn_context(command, cwd, expose_session_environment, ctx):
    env = dict(get_shell_env())
    for key in ("TAU_SESSION_ID", "TAU_SESSION_FILE", "TAU_PROVIDER", "TAU_MODEL", "TAU_REASONING_LEVEL"):
        env.pop(key, None)
    if expose_session_environment and ctx:
        session_manager = ctx.get("sessionManager")
        model = ctx.get("model")
        if session_manager:
            env["TAU_SESSION_ID"] = session_manager.get_session_id()
            session_file = session_manager.get_session_file()
            if session_file:
                env["TAU_SESSION_FILE"] = session_file
        if model:
            env["TAU_PROVIDER"] = model.provider
            env["TAU_MODEL"] = model.id
        if ctx.get("thinkingLevel"):
            env["TAU_REASONING_LEVEL"] = ctx["thinkingLevel"]
    return {"command": command, "cwd": cwd, "env": env}


def _exec_local(command, cwd, on_data, signal_=None, timeout=None, env=None, shell_path=None):
    """Port of createLocalShellOperations().exec()."""
    timeout_ms = _resolve_timeout_ms(timeout)
    if signal_ is not None and signal_.aborted:
        raise RuntimeError("aborted")
    shell_config = get_shell_config(shell_path)
    if not os.path.exists(cwd):
        raise ValueError(f"Working directory does not exist: {cwd}\nCannot execute bash commands.")

    proc = subprocess.Popen(
        [shell_config.shell, *shell_config.args, command],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    if proc.pid:
        track_detached_child_pid(proc.pid)
    started_at = time.monotonic()
    shell_exited_after_ms = None
    timed_out = False
    exited_before_deadline_after_ms = None

    def on_abort():
        if proc.pid:
            kill_process_tree(proc.pid)

    if signal_ is not None:
        if signal_.aborted:
            on_abort()
        else:
            signal_.addEventListener(on_abort)

    timer = None
    try:
        if timeout_ms is not None:
            def fire():
                nonlocal timed_out, exited_before_deadline_after_ms
                timed_out = True
                exited_before_deadline_after_ms = shell_exited_after_ms
                if proc.pid:
                    kill_process_tree(proc.pid)

            timer = threading.Timer(timeout_ms / 1000, fire)
            timer.daemon = True
            timer.start()

        # Stream stdout and stderr in threads. Each pump owns its stream and
        # closes it when the read ends; closing from the main thread while a
        # pump is blocked in read() would deadlock (the close waits on the
        # buffer lock the read holds).
        def pump(stream):
            try:
                while True:
                    chunk = stream.read(65536)
                    if not chunk:
                        break
                    on_data(chunk)
            except (OSError, ValueError):
                pass
            finally:
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass

        threads = [
            threading.Thread(target=pump, args=(proc.stdout,), daemon=True),
            threading.Thread(target=pump, args=(proc.stderr,), daemon=True),
        ]
        for t in threads:
            t.start()

        # Wait for the shell exit, then give stdio a grace period for stragglers.
        exit_code = proc.wait()
        shell_exited_after_ms = (time.monotonic() - started_at) * 1000
        deadline = time.monotonic() + EXIT_STDIO_GRACE_MS / 1000
        for t in threads:
            remaining = deadline - time.monotonic()
            if remaining > 0:
                t.join(timeout=remaining)
            if t.is_alive():
                # Background processes still hold the pipes; abandon reading them.
                break

        if signal_ is not None and signal_.aborted:
            raise RuntimeError("aborted")
        if exit_code is None:
            resolved_exit_code = 1
        elif exit_code < 0:
            # Python reports signal death as a negative returncode; shell convention is 128 + signal.
            resolved_exit_code = 128 + (-exit_code)
        else:
            resolved_exit_code = exit_code
        if timed_out:
            raise ShellTimeoutError(
                timeout,
                {"exitCode": resolved_exit_code, "afterSeconds": round(exited_before_deadline_after_ms / 100) / 10}
                if exited_before_deadline_after_ms is not None
                else None,
            )
        return {"exitCode": resolved_exit_code}
    finally:
        if proc.pid:
            untrack_detached_child_pid(proc.pid)
        if timer is not None:
            timer.cancel()
        if signal_ is not None:
            signal_.removeEventListener(on_abort)
        # The pipe streams are closed by their pump threads. When a background
        # process still holds the write end, a pump stays blocked in read() and
        # its stream must not be closed from here.


def _output_file_details(snapshot):
    file = snapshot.full_output_file
    if file is None:
        return {}
    return {"fullOutputPath": file.path} if file.kind == "saved" else {"fullOutputError": file.error}


def create_bash_tool(cwd: str, shell_path=None, expose_session_environment: bool = True, command_prefix=None):
    def execute(tool_call_id, params, signal_=None, on_update=None, ctx=None):
        command = params["command"]
        timeout = params.get("timeout")
        resolved_command = f"{command_prefix}\n{command}" if command_prefix else command
        effective_cwd = (ctx or {}).get("cwd") or cwd
        spawn_context = _resolve_spawn_context(resolved_command, effective_cwd, expose_session_environment, ctx)

        output = OutputAccumulator(temp_file_prefix="tau-bash")
        accepting_output = True
        last_update_at = [0.0]
        update_dirty = [False]

        def emit_output_update():
            if on_update is None or not update_dirty[0]:
                return
            update_dirty[0] = False
            last_update_at[0] = time.time() * 1000
            snapshot = output.snapshot(persist_if_truncated=True)
            details = {"truncation": snapshot.truncation.to_dict() if snapshot.truncation.truncated else None}
            details.update(_output_file_details(snapshot))
            on_update(
                AgentToolResult(
                    content=[TextContent(text=snapshot.content or "")],
                    details=details,
                )
            )

        def schedule_output_update():
            if on_update is None:
                return
            update_dirty[0] = True
            delay = BASH_UPDATE_THROTTLE_MS - (time.time() * 1000 - last_update_at[0])
            if delay <= 0:
                emit_output_update()
            else:
                timer = threading.Timer(delay / 1000, emit_output_update)
                timer.daemon = True
                timer.start()

        def handle_data(data: bytes):
            nonlocal accepting_output
            if not accepting_output:
                return
            output.append(data)
            schedule_output_update()

        def finish_output():
            nonlocal accepting_output
            accepting_output = False
            output.finish()
            emit_output_update()
            output.close_temp_file()
            return output.snapshot(persist_if_truncated=True)

        def format_output(snapshot, empty_text="(no output)"):
            truncation = snapshot.truncation
            text = snapshot.content or empty_text
            details = None
            if truncation.truncated:
                details = {"truncation": truncation.to_dict()}
                details.update(_output_file_details(snapshot))
                file = snapshot.full_output_file
                if file is None:
                    full_output = "Full output: unavailable"
                elif file.kind == "failed":
                    full_output = f"Could not save the full output: {file.error}"
                else:
                    full_output = f"Full output: {file.path}"
                start_line = truncation.total_lines - truncation.output_lines + 1
                end_line = truncation.total_lines
                if truncation.last_line_partial:
                    last_line_size = format_size(output.get_last_line_bytes())
                    text += f"\n\n[Showing last {format_size(truncation.output_bytes)} of line {start_line} (line is {last_line_size}). {full_output}]"
                elif truncation.truncated_by == "lines":
                    text += f"\n\n[Showing lines {start_line}-{end_line} of {truncation.total_lines}. {full_output}]"
                else:
                    text += f"\n\n[Showing lines {start_line}-{end_line} of {truncation.total_lines} ({format_size(DEFAULT_MAX_BYTES)} limit). {full_output}]"
            return {"text": text, "details": details}

        def append_status(text: str, status: str) -> str:
            return f"{text}\n\n{status}" if text else status

        started_at = time.monotonic()
        try:
            try:
                result = _exec_local(
                    spawn_context["command"],
                    spawn_context["cwd"],
                    handle_data,
                    signal_=signal_,
                    timeout=timeout,
                    env=spawn_context["env"],
                    shell_path=shell_path,
                )
                exit_code = result["exitCode"]
            except Exception as err:
                snapshot = finish_output()
                text = format_output(snapshot, "")["text"]
                if isinstance(err, RuntimeError) and str(err) == "aborted":
                    raise ValueError(append_status(text, "Command aborted"))
                if isinstance(err, ShellTimeoutError):
                    timeout_secs = str(err).split(":", 1)[1]
                    status = f"Command timed out after {timeout_secs} seconds"
                    if err.shell_exit:
                        status += (
                            f". The shell exited with code {err.shell_exit['exitCode']} after "
                            f"{err.shell_exit['afterSeconds']} seconds, but background processes it started "
                            f"kept writing output until the timeout."
                        )
                    raise ValueError(append_status(text, status))
                raise

            snapshot = finish_output()
            formatted = format_output(snapshot)
            output_text = formatted["text"]
            details = formatted["details"]
            if exit_code is None:
                raise ValueError(append_status(output_text, "Command terminated without an exit code"))
            wall_time_seconds = round((time.monotonic() - started_at) / 100) / 10
            full_output = output.read_full_output(STRUCTURED_OUTPUT_MAX_BYTES)
            structured_content = {
                "output": full_output.content,
                "truncated": full_output.truncated,
                "exit_code": exit_code,
                "wall_time_seconds": wall_time_seconds,
            }
            if full_output.truncated and snapshot.full_output_file is not None:
                if snapshot.full_output_file.kind == "saved":
                    structured_content["full_output_path"] = snapshot.full_output_file.path
                else:
                    structured_content["full_output_error"] = snapshot.full_output_file.error
            if exit_code != 0:
                return AgentToolResult(
                    content=[TextContent(text=append_status(output_text, f"Command exited with code {exit_code}"))],
                    details=details,
                    structured_content=structured_content,
                    is_error=True,
                )
            return AgentToolResult(content=[TextContent(text=output_text)], details=details, structured_content=structured_content)
        finally:
            pass

    description = (
        f"Execute a bash command in the current working directory. Returns stdout and stderr. "
        f"Output is truncated to last {DEFAULT_MAX_LINES} lines or {DEFAULT_MAX_BYTES // 1024}KB (whichever is hit first). "
        f"If truncated, full output is saved to a temp file. Optionally provide a timeout in seconds."
    )
    return AgentTool(
        name="bash",
        label="bash",
        description=description,
        parameters=BASH_SCHEMA,
        output_schema=BASH_OUTPUT_SCHEMA,
        execute=execute,
    )


bash_prompt_snippet = BASH_TOOL_SYSTEM_PROMPT_CONTRIBUTION["snippet"]
bash_prompt_guidelines = BASH_TOOL_SYSTEM_PROMPT_CONTRIBUTION["guidelines"]