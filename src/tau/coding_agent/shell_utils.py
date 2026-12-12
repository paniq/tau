"""Port of utils/shell.ts (POSIX subset): shell config, env, process-tree kill."""

from __future__ import annotations

import os
import signal
import shutil
import subprocess
from dataclasses import dataclass

from .config import get_bin_dir

SHELL_COMMAND_ENV_VAR = "TAU_BASH_COMMAND"


@dataclass
class ShellConfig:
    shell: str
    args: list
    command_transport: str = "argv"  # argv | stdin | env


def _shell_path_exists(path: str) -> bool:
    try:
        return os.path.exists(path) and os.access(path, os.X_OK)
    except OSError:
        return False


def _get_bash_shell_config(shell: str) -> ShellConfig:
    return ShellConfig(shell=shell, args=["-c"])


def get_shell_config(custom_shell_path=None) -> ShellConfig:
    if custom_shell_path:
        if _shell_path_exists(custom_shell_path):
            return _get_bash_shell_config(custom_shell_path)
        raise ValueError(f"Custom shell path not found: {custom_shell_path}")
    if _shell_path_exists("/bin/bash"):
        return _get_bash_shell_config("/bin/bash")
    bash_on_path = shutil.which("bash")
    if bash_on_path:
        return _get_bash_shell_config(bash_on_path)
    return ShellConfig(shell="sh", args=["-c"])


def get_shell_env() -> dict:
    bin_dir = get_bin_dir()
    path_key = next((k for k in os.environ if k.lower() == "path"), "PATH")
    current_path = os.environ.get(path_key, "")
    path_entries = [p for p in current_path.split(os.pathsep) if p]
    has_bin_dir = bin_dir in path_entries
    updated_path = current_path if has_bin_dir else os.pathsep.join(p for p in [bin_dir, current_path] if p)
    env = dict(os.environ)
    env[path_key] = updated_path
    return env


def sanitize_binary_output(text: str) -> str:
    import re

    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufff9-\ufffb]", "", text)


_tracked_detached_child_pids: set = set()


def track_detached_child_pid(pid: int) -> None:
    _tracked_detached_child_pids.add(pid)


def untrack_detached_child_pid(pid: int) -> None:
    _tracked_detached_child_pids.discard(pid)


def kill_process_tree(pid: int) -> None:
    """Kill a process and all its children (POSIX: process group)."""
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass