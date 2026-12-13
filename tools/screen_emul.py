#!/usr/bin/env python3
"""Minimal terminal screen emulator for verifying TUI output.

Feeds a byte stream (from a PTY capture) through a simple terminal state machine
and returns the resulting text screen. Enough to check that a fullscreen TUI
actually leaves visible content (cursor positioning, line clearing, alt screen),
not a full vt100.

Used by tools/pty_capture.py to verify what `tau` (or `tau-node`) renders.
"""

import re


class Screen:
    def __init__(self, rows, cols):
        self.rows, self.cols = rows, cols
        self.buf = [[" "] * cols for _ in range(rows)]
        self.cr = self.cc = 0  # 0-indexed cursor row/col

    def _clamp(self):
        self.cr = max(0, min(self.rows - 1, self.cr))
        self.cc = max(0, min(self.cols - 1, self.cc))

    def feed(self, data: str):
        i = 0
        n = len(data)
        while i < n:
            ch = data[i]
            if ch == "\x1b":
                m2 = re.match(r"\x1b\[\?(\d+)([A-Za-z])", data[i:])
                if m2:
                    i += m2.end()
                    continue  # ignore private modes (?1049h alt screen, ?25l cursor, ...)
                m = re.match(r"\x1b\[([\x30-\x3f]*)([A-Za-z])", data[i:])
                if m:
                    params, final = m.group(1), m.group(2)
                    i += m.end()
                    nums = []
                    for part in params.split(";") if params else []:
                        try:
                            nums.append(int(part))
                        except ValueError:
                            nums.append(0)  # non-numeric parameter bytes (e.g. ">1")
                    if final in ("H", "f"):
                        r = (nums[0] - 1) if len(nums) > 0 and nums[0] else 0
                        c = (nums[1] - 1) if len(nums) > 1 and nums[1] else 0
                        self.cr, self.cc = r, c
                    elif final == "A":
                        self.cr -= (nums[0] if nums else 1)
                    elif final == "B":
                        self.cr += (nums[0] if nums else 1)
                    elif final == "C":
                        self.cc += (nums[0] if nums else 1)
                    elif final == "D":
                        self.cc -= (nums[0] if nums else 1)
                    elif final == "K":
                        mode = nums[0] if nums else 0
                        if mode == 0:
                            for c in range(self.cc, self.cols):
                                self.buf[self.cr][c] = " "
                        elif mode == 1:
                            for c in range(0, self.cc + 1):
                                self.buf[self.cr][c] = " "
                        else:
                            self.buf[self.cr] = [" "] * self.cols
                    elif final == "J":
                        mode = nums[0] if nums else 0
                        if mode == 0:
                            for c in range(self.cc, self.cols):
                                self.buf[self.cr][c] = " "
                            for r in range(self.cr + 1, self.rows):
                                self.buf[r] = [" "] * self.cols
                        elif mode == 1:
                            for r in range(0, self.cr):
                                self.buf[r] = [" "] * self.cols
                            for c in range(0, self.cols):
                                self.buf[self.cr][c] = " "
                        else:
                            self.buf = [[" "] * self.cols for _ in range(self.rows)]
                    elif final == "m":
                        pass  # SGR / colors: ignored for content
                    continue
                # OSC or other escape: skip the ESC and let the rest decode as text
                # (OSC payloads are terminated by BEL or ST; skip a bounded run).
                if i + 1 < n and data[i + 1] == "]":
                    j = i + 2
                    while j < n and data[j] not in ("\x07", "\x1b"):
                        j += 1
                    if j < n and data[j] == "\x1b":
                        # ST terminator: skip the backslash too, or it leaks into the buffer.
                        i = j + 2 if j + 1 < n and data[j + 1] == "\\" else j + 1
                    else:
                        i = j
                    continue
                i += 1
                continue
            elif ch == "\r":
                self.cc = 0
                i += 1
            elif ch == "\n":
                self.cr += 1
                i += 1
            elif ch == "\b":
                self.cc -= 1
                i += 1
            elif ch == "\t":
                self.cc = (self.cc // 8 + 1) * 8
                i += 1
            else:
                self._clamp()
                if 0 <= self.cr < self.rows and 0 <= self.cc < self.cols:
                    self.buf[self.cr][self.cc] = ch
                self.cc += 1
                i += 1
        self._clamp()

    def text(self):
        return "\n".join("".join(row).rstrip() for row in self.buf)


ANSI_RE = re.compile(r"\x1b\[[\x20-\x2f]*[\x30-\x3f]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)