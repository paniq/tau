#!/usr/bin/env python3
"""Drive tau in a PTY with a timed keystroke script and dump screens at checkpoints.

Usage:
  python3 tools/pty_drive.py --cwd ~/tmp/x --argv --model p/m \
      --step 8:"read b.txt" --step 8.5:"\r" --step 40:"/settings\r" \
      --dump-at 45 --plain

--step takes absolute seconds from launch. --dump-at reconstructs the screen from
the captured output up to that second; without any --dump-at the final screen is
printed.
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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cwd", default=os.getcwd())
    ap.add_argument("--rows", type=int, default=40)
    ap.add_argument("--cols", type=int, default=100)
    ap.add_argument("--plain", action="store_true")
    ap.add_argument("--step", action="append", default=[],
                    help="SECONDS:bytes-to-send, absolute seconds from start (repeatable)")
    ap.add_argument("--dump-at", type=float, action="append", default=[],
                    help="seconds at which to reconstruct and print the screen")
    ap.add_argument("--argv", nargs=argparse.REMAINDER, default=[])
    args = ap.parse_args()

    steps = []
    for spec in args.step:
        seconds, _, payload = spec.partition(":")
        steps.append((float(seconds), payload.encode().decode("unicode_escape").encode("latin-1")))

    env = dict(os.environ)
    env["TERM"] = "xterm-256color"
    pid, fd = pty.fork()
    if pid == 0:
        os.chdir(args.cwd)
        os.execv(TAU_PY, ["tau"] + args.argv)
    fcntl.ioctl(fd, tmod.TIOCSWINSZ, struct.pack("HHHH", args.rows, args.cols, 0, 0))

    output = b""
    marks = []  # (seconds, bytes received so far)
    t0 = time.time()
    deadline = t0 + max((s for s, _ in steps), default=0) + 8
    pending = list(steps)
    while time.time() < deadline:
        r, _, _ = select.select([fd], [], [], 0.2)
        if r:
            try:
                data = os.read(fd, 65536)
            except OSError:
                break
            if not data:
                break
            output += data
            marks.append((time.time() - t0, len(output)))
        now = time.time() - t0
        while pending and now >= pending[0][0]:
            os.write(fd, pending.pop(0)[1])
    try:
        os.close(fd)
    except OSError:
        pass

    def screen_at(seconds):
        limit = next((n for t, n in reversed(marks) if t <= seconds), len(output))
        screen = Screen(args.rows, args.cols)
        screen.feed(output[:limit].decode("utf-8", errors="replace"))
        text = screen.text()
        return strip_ansi(text) if args.plain else text

    sys.stderr.write(f"[captured {len(output)} bytes]\n")
    for seconds in args.dump_at:
        print(f"----- screen at {seconds}s -----")
        print(screen_at(seconds))
    if not args.dump_at:
        print(screen_at(deadline - t0))


if __name__ == "__main__":
    main()