"""Port of tau-mcp/src/transports/stdio.ts + lines.ts.

Spawns the server as a process in its own session (process group), reads
newline-delimited JSON-RPC from stdout on a reader thread, keeps a bounded
stderr tail for diagnostics, and shuts the tree down per the spec: close
stdin, SIGTERM after a grace period, SIGKILL after the close timeout.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
from typing import List, Optional

from .base import DEFAULT_MAX_MESSAGE_BYTES, TransportEvents
from ..jsonrpc import McpConnectionClosedError

DEFAULT_CLOSE_TIMEOUT_MS = 2_000
STDIN_CLOSE_GRACE_MS = 500
DEFAULT_MAX_STDERR_BYTES = 64 * 1024


def _kill_process_tree(proc: subprocess.Popen, sig):
    pid = proc.pid
    if pid is None:
        return
    try:
        os.killpg(pid, sig)
        return
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        proc.send_signal(sig)
    except (ProcessLookupError, OSError):
        pass


class _LineReader:
    """Newline-delimited JSON framing over stdout bytes, with a stderr tail."""

    def __init__(self, max_message_bytes: int, max_stderr_bytes: int, on_message, on_error):
        self._max_message_bytes = max_message_bytes
        self._max_stderr_bytes = max_stderr_bytes
        self._on_message = on_message
        self._on_error = on_error
        self._chunks: List[bytes] = []
        self._pending_bytes = 0
        self._stderr_tail = b""
        self._lock = threading.Lock()

    @property
    def stderr(self) -> str:
        with self._lock:
            return self._stderr_tail.decode("utf-8", errors="replace")

    def read_stdout(self, chunk: bytes):
        data = chunk
        start = 0
        while True:
            newline = data.find(b"\n", start)
            if newline < 0:
                if start < len(data):
                    self._chunks.append(data[start:])
                    self._pending_bytes += len(data) - start
                if self._pending_bytes > self._max_message_bytes:
                    self._chunks = []
                    self._pending_bytes = 0
                    self._on_error(Exception(f"MCP stdio message exceeds {self._max_message_bytes} bytes"))
                return
            line = data[start:newline]
            if self._chunks:
                self._chunks.append(line)
                line = b"".join(self._chunks)
                self._chunks = []
                self._pending_bytes = 0
            start = newline + 1
            if len(line) > self._max_message_bytes:
                self._on_error(Exception(f"MCP stdio message exceeds {self._max_message_bytes} bytes"))
                continue
            text = line.decode("utf-8", errors="replace").rstrip("\r")
            if not text.strip():
                continue
            try:
                self._on_message(json.loads(text))
            except Exception as error:
                self._on_error(error)

    def read_stderr(self, chunk: bytes):
        with self._lock:
            self._stderr_tail = (self._stderr_tail + chunk)[-self._max_stderr_bytes :]

    def end(self):
        remainder = b"".join(self._chunks)
        if remainder.decode("utf-8", errors="replace").strip():
            self._on_error(Exception("MCP stdio server closed with an incomplete JSON-RPC message"))
        self._chunks = []
        self._pending_bytes = 0


class StdioTransport(TransportEvents):
    def __init__(
        self,
        command: str,
        args: Optional[List[str]] = None,
        cwd: Optional[str] = None,
        env: Optional[dict] = None,
        inherit_env: bool = True,
        max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
        max_stderr_bytes: int = DEFAULT_MAX_STDERR_BYTES,
        close_timeout_ms: int = DEFAULT_CLOSE_TIMEOUT_MS,
    ):
        super().__init__()
        self.command = command
        self.args = list(args or [])
        self.cwd = cwd
        self.env = dict(env or {})
        self.inherit_env = inherit_env
        self.close_timeout_ms = close_timeout_ms
        self._lines = _LineReader(
            max_message_bytes,
            max_stderr_bytes,
            on_message=self.emit_message,
            on_error=self.emit_error,
        )
        self._proc: Optional[subprocess.Popen] = None
        self._started = False
        self._closed = False
        self._write_lock = threading.Lock()

    @property
    def stderr(self) -> str:
        return self._lines.stderr

    def start(self):
        if self._started:
            raise Exception("MCP stdio transport already started")
        if self._closed:
            raise McpConnectionClosedError()
        self._started = True
        env = dict(os.environ) if self.inherit_env else {}
        env.update(self.env)
        try:
            proc = subprocess.Popen(
                [self.command, *self.args],
                cwd=self.cwd,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as error:
            raise Exception(f"Failed to start MCP server {self.command!r}: {error}") from error
        self._proc = proc

        threading.Thread(target=self._pump_stdout, args=(proc,), daemon=True).start()
        threading.Thread(target=self._pump_stderr, args=(proc,), daemon=True).start()
        threading.Thread(target=self._wait_exit, args=(proc,), daemon=True).start()

    def _pump_stdout(self, proc: subprocess.Popen):
        assert proc.stdout is not None
        fileno = proc.stdout.fileno()
        try:
            while True:
                chunk = os.read(fileno, 65536)
                if not chunk:
                    break
                self._lines.read_stdout(chunk)
        except (OSError, ValueError):
            pass

    def _pump_stderr(self, proc: subprocess.Popen):
        assert proc.stderr is not None
        fileno = proc.stderr.fileno()
        try:
            while True:
                chunk = os.read(fileno, 4096)
                if not chunk:
                    break
                self._lines.read_stderr(chunk)
        except (OSError, ValueError):
            pass

    def _wait_exit(self, proc: subprocess.Popen):
        proc.wait()
        self._lines.end()
        if not self._closed:
            # A server that ended on its own can leave children behind.
            _kill_process_tree(proc, signal.SIGTERM)
        self._proc = None
        self.emit_close()

    def send(self, message: dict):
        proc = self._proc
        if not self._started or self._closed or proc is None or proc.stdin is None:
            raise McpConnectionClosedError()
        payload = (json.dumps(message, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
        with self._write_lock:
            try:
                proc.stdin.write(payload)
                proc.stdin.flush()
            except (OSError, ValueError) as error:
                raise McpConnectionClosedError() from error

    def close(self):
        if self._closed:
            return
        self._closed = True
        proc = self._proc
        if proc is None:
            self.emit_close()
            return
        close_timeout = self.close_timeout_ms / 1000
        grace = min(STDIN_CLOSE_GRACE_MS, self.close_timeout_ms) / 1000

        def _term():
            if proc.poll() is None:
                _kill_process_tree(proc, signal.SIGTERM)

        def _kill():
            if proc.poll() is None:
                _kill_process_tree(proc, signal.SIGKILL)

        timer = threading.Timer(grace, _term)
        killer = threading.Timer(grace + close_timeout, _kill)
        timer.daemon = killer.daemon = True
        timer.start()
        killer.start()
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            proc.wait(timeout=grace + close_timeout + 1)
        except subprocess.TimeoutExpired:
            pass
        timer.cancel()
        killer.cancel()
        # _wait_exit emits close once the process is reaped.