"""A backgrounded process that keeps the output pipes open must not hang the tool.

When a command like `cd dir && nohup server & sleep 1; work` finishes its foreground
work, the backgrounded subshell still holds the stdout/stderr pipes. The pump threads
stay blocked reading them, and closing those pipes from the tool thread deadlocked
against the blocked read — the tool never returned, and because the finally block
disarmed the timeout and the abort listener first, neither stop nor timeout could
finish the run.
"""

import os
import signal
import subprocess
import tempfile
import threading
import time
import unittest

from tau.ai.event_stream import AbortSignal
from tau.coding_agent.tools.bash import ShellTimeoutError, _exec_local


def _port():
    # Distinct per run so parallel test workers do not collide.
    return str(8600 + (os.getpid() % 300))


class BackgroundPipeHolderTest(unittest.TestCase):
    def test_a_returned_command_with_a_pipe_holding_background_process_does_not_hang(self):
        port = _port()
        # The `cd ... && nohup ... &` compound form matters: bash runs it in a subshell
        # that stays alive holding the inherited stdout/stderr pipes.
        command = f"cd {tempfile.gettempdir()} && nohup python3 -m http.server {port} >/dev/null 2>&1 & sleep 0.2; echo up"
        done = threading.Event()

        def run():
            try:
                _exec_local(command, tempfile.gettempdir(), lambda chunk: None, timeout=30)
            except Exception:
                pass
            finally:
                done.set()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            self.assertTrue(done.wait(timeout=15), "bash tool call never returned")
        finally:
            subprocess.run(["pkill", "-f", f"http[.]server {port}"], capture_output=True)

    def test_abort_kills_a_running_foreground_command(self):
        done = threading.Event()
        outcome = []
        signal_ = AbortSignal()

        def run():
            try:
                _exec_local("sleep 60", tempfile.gettempdir(), lambda chunk: None, signal_=signal_, timeout=30)
                outcome.append("returned")
            except RuntimeError as error:
                outcome.append(str(error))
            except ShellTimeoutError:
                outcome.append("timeout")
            finally:
                done.set()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        time.sleep(1)
        signal_.abort()
        try:
            self.assertTrue(done.wait(timeout=15), "abort did not unblock the bash tool call")
            self.assertEqual(outcome, ["aborted"])
        finally:
            subprocess.run(["pkill", "-f", "sl""eep 60"], capture_output=True)

    def test_the_timeout_still_fires_after_the_shell_exits_but_before_the_tool_returns(self):
        # The timeout must kill the process group even if the shell exits on its own;
        # the command here keeps running in the foreground past the deadline.
        done = threading.Event()
        outcome = []

        def run():
            try:
                _exec_local("sleep 30", tempfile.gettempdir(), lambda chunk: None, timeout=1)
                outcome.append("returned")
            except ShellTimeoutError:
                outcome.append("timeout")
            finally:
                done.set()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            self.assertTrue(done.wait(timeout=15), "timeout did not unblock the bash tool call")
            self.assertEqual(outcome, ["timeout"])
        finally:
            subprocess.run(["pkill", "-f", "sl""eep 30"], capture_output=True)


if __name__ == "__main__":
    unittest.main()