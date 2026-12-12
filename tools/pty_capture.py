#!/usr/bin/env python3
"""PTY capture harness: run a tau binary in a pseudo-terminal and dump its screen.

This is the verification tool for the TUI. It runs the given command under a PTY
with a fixed window size, optionally types a prompt, lets it settle, then feeds
the captured output through the screen emulator and prints the resulting screen.

Usage:
  python3 tools/pty_capture.py                       # capture `tau` startup screen
  python3 tools/pty_capture.py --node               # capture `tau-node` (original)
  python3 tools/pty_capture.py --type "hello"       # type text before settling
  python3 tools/pty_capture.py --send "\\r"          # send raw bytes (e.g. Enter)
  python3 tools/pty_capture.py --rows 40 --cols 120 --settle 5 --total 9
  python3 tools/pty_capture.py --plain              # strip ANSI from the dump
  python3 tools/pty_capture.py --cwd /some/project  # run in a project dir

Compare the Python port's screen against `--node` to check fidelity.
"""

import argparse
import fcntl
import os
import pty
import select
import struct
import sys
import termios as tmod
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from screen_emul import Screen, strip_ansi

TAU_PY = "/home/lritter/.tau/agent/bin/tau"
TAU_NODE = "/home/lritter/.tau/agent/bin/tau-node"


def capture(binary, argv, rows, cols, settle, total, type_text, send_bytes, use_real_agent_dir):
    env = dict(os.environ)
    if use_real_agent_dir:
        env.pop("TAU_CODING_AGENT_DIR", None)
    env["TERM"] = "xterm-256color"
    pid, fd = pty.fork()
    if pid == 0:
        os.chdir(os.environ.get("PTA_CAPTURE_CWD", os.path.expanduser("~")))
        os.execv(binary, [os.path.basename(binary)] + argv)
    fcntl.ioctl(fd, tmod.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    output = b""
    start = time.time()
    typed = sent = False
    while time.time() < start + total:
        r, _, _ = select.select([fd], [], [], 0.3)
        if r:
            try:
                data = os.read(fd, 65536)
            except OSError:
                break
            if not data:
                break
            output += data
        if type_text and not typed and time.time() > start + settle:
            os.write(fd, type_text.encode())
            typed = True
        if send_bytes and not sent and time.time() > start + settle:
            os.write(fd, send_bytes.encode().decode("unicode_escape").encode("latin-1"))
            sent = True
    try:
        os.close(fd)
    except OSError:
        pass
    try:
        os.waitpid(pid, os.WNOHANG)
    except (ChildProcessError, OSError):
        pass
    return output


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--node", action="store_true", help="capture tau-node (the original) instead of the port")
    ap.add_argument("--argv", nargs=argparse.REMAINDER, default=[], help="extra tau arguments")
    ap.add_argument("--rows", type=int, default=40)
    ap.add_argument("--cols", type=int, default=120)
    ap.add_argument("--settle", type=float, default=4.0, help="seconds before typing/sending")
    ap.add_argument("--total", type=float, default=9.0, help="total capture seconds")
    ap.add_argument("--type", dest="type_text", default=None, help="text to type after settle")
    ap.add_argument("--send", default=None, help="raw bytes to send after settle (escape sequences ok)")
    ap.add_argument("--plain", action="store_true", help="strip ANSI escapes from the screen dump")
    ap.add_argument("--real-agent-dir", action="store_true", default=True, help="use ~/.tau/agent (default)")
    ap.add_argument("--test-agent-dir", action="store_true", help="use /tmp/tau-test-agent instead")
    args = ap.parse_args()

    binary = TAU_NODE if args.node else TAU_PY
    if args.test_agent_dir:
        os.environ["TAU_CODING_AGENT_DIR"] = "/tmp/tau-test-agent"
        args.real_agent_dir = False

    output = capture(
        binary, args.argv, args.rows, args.cols, args.settle, args.total,
        args.type_text, args.send, args.real_agent_dir,
    )
    screen = Screen(args.rows, args.cols)
    screen.feed(output.decode("utf-8", errors="replace"))
    text = screen.text()
    if args.plain:
        text = strip_ansi(text)
    sys.stderr.write(f"[captured {len(output)} bytes from {binary}]\n")
    print(text)


if __name__ == "__main__":
    main()