"""Fullscreen interactive TUI for the Python port.

A faithful-in-spirit recreation of tau's fullscreen interactive mode: alternate
screen, scrollable transcript with streaming, multi-line editor, footer status
bar, slash commands, and themed ANSI rendering.

Scope notes vs the original TuiAltScreen: this covers the core interactive
experience (transcript, editor, streaming, status, common slash commands,
interrupt). It omits the tau-tui framework extras: LaTeX rendering, terminal
image graphics, autocomplete overlays, mouse selection/copy-on-select, in-app
search, and the full keybinding/undo/kill-ring editor stack.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import select
import shlex
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import tty
import time
import uuid
from typing import List, Optional, Tuple

from .markdown import _split_wrappable, _split_wrappable_spans
from .theme import Theme, load_theme, visible_width
from .tree import TreeSelector
from ..coding_agent.open_browser import open_browser
from ..coding_agent.tools.truncate import DEFAULT_MAX_BYTES, format_size

# ANSI helpers -----------------------------------------------------------------

CSI = "\x1b["


_visible_width = visible_width


_ESCAPE_RE = re.compile(r"\x1b\[[\x20-\x2f]*[\x30-\x3f]*[@-~]|\x1b\][^\x07]*\x07|\x1b[@-Z\\-_]")


def _cursor_styled(line: str, col: int) -> str:
    """Insert the fake cursor (reverse video) at visible column `col`, skipping escapes."""
    global _ESCAPE_RE
    if _ESCAPE_RE is None:
        _ESCAPE_RE = re.compile(r"\x1b\[[\x20-\x2f]*[\x30-\x3f]*[@-~]|\x1b\][^\x07]*\x07|\x1b[@-Z\\-_]")
    out = []
    visible = 0
    i = 0
    while i < len(line):
        if line[i] == "\x1b":
            m = _ESCAPE_RE.match(line, i)
            if m:
                out.append(m.group(0))
                i = m.end()
                continue
        if visible == col:
            out.append("\x1b[7m" + line[i] + "\x1b[27m")
            visible += 1
        else:
            out.append(line[i])
            visible += 1
        i += 1
    if visible == col:
        out.append("\x1b[7m \x1b[27m")
    return "".join(out)


def _caret_span(spans: List[Tuple[str, int]], col: int) -> int:
    """Index of the display row a caret at column `col` belongs to: the last span starting
    at or before it, so a caret sitting on a row break lands at the start of the next row."""
    index = 0
    for position, (_, start) in enumerate(spans):
        if start <= col:
            index = position
    return index


def _scroll_border(direction: str, hidden: int, width: int) -> str:
    """A box border carrying how many lines are hidden past it, ported from the
    reference's createScrollBorder."""
    label = f" {direction} {hidden} more "
    label_width = _visible_width(label)
    if label_width + 2 <= width:
        left = (width - label_width) // 2
        return "─" * left + label + "─" * (width - left - label_width)
    indicator = f"─── {direction} {hidden} more "
    remaining = width - _visible_width(indicator)
    if remaining >= 0:
        return indicator + "─" * remaining
    return _truncate_to_width(indicator, max(0, width - 3)) + "..."


def _truncate_to_width(text: str, width: int) -> str:
    """Cut `text` to `width` visible characters, preserving ANSI escape sequences."""
    global _ESCAPE_RE
    if _ESCAPE_RE is None:
        import re

        _ESCAPE_RE = re.compile(r"\x1b\[[\x20-\x2f]*[\x30-\x3f]*[@-~]|\x1b\][^\x07]*\x07|\x1b[@-Z\\-_]")
    if _visible_width(text) <= width:
        return text
    result = []
    visible = 0
    i = 0
    n = len(text)
    while i < n and visible < width:
        if text[i] == "\x1b":
            m = _ESCAPE_RE.match(text, i)
            if m:
                result.append(m.group(0))
                i = m.end()
                continue
        result.append(text[i])
        visible += 1
        i += 1
    result.append("\x1b[0m")
    return "".join(result)



def _break_token(text: str, width: int) -> List[str]:
    """Break one token over lines, counting visible width only.

    Escape sequences ride along with the chunk they open, so a cut never
    lands inside a sequence even though the token carries styling.
    """
    chunks: List[str] = []
    current = ""
    used = 0
    i = 0
    n = len(text)
    while i < n:
        if text[i] == "\x1b":
            m = _ESCAPE_RE.match(text, i)
            if m:
                current += m.group(0)
                i = m.end()
                continue
        char = text[i]
        char_width = _visible_width(char)
        if used + char_width > width:
            chunks.append(current)
            current, used = "", 0
        current += char
        used += char_width
        i += 1
    if current:
        chunks.append(current)
    return chunks or [text]


def _wrap_tool_line(text: str, width: int) -> List[str]:
    """Wrap a tool call line over words.

    Breaks happen at word boundaries; a token longer than `width` is broken by
    `_break_token` instead of being truncated away.
    """
    if _visible_width(text) <= width:
        return [text]
    lines: List[str] = []
    current = ""
    pending_ws = ""
    for token in re.split(r"(\s+)", text):
        if not token:
            continue
        if token.isspace():
            pending_ws = token
            continue
        if _visible_width(token) > width:
            if current:
                lines.append(current)
                current = ""
            chunks = _break_token(token, width)
            lines.extend(chunks[:-1])
            current = chunks[-1]
            pending_ws = ""
            continue
        if current and _visible_width(current) + _visible_width(pending_ws) + _visible_width(token) > width:
            lines.append(current)
            current = token
            pending_ws = ""
        else:
            current += pending_ws + token
            pending_ws = ""
    if current:
        lines.append(current)
    return lines or [text]

class Terminal:
    def __init__(self):
        self.fd = sys.stdin.fileno()
        self.old_termios = None
        self._size = (80, 24)
        self._cursor_visible = False

    def setup(self):
        self.old_termios = termios.tcgetattr(self.fd)
        tty.setraw(self.fd)
        self._update_size()

    def teardown(self):
        if self.old_termios is not None:
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old_termios)
            self.old_termios = None

    def _update_size(self):
        try:
            from fcntl import ioctl
            import array
            import struct

            data = ioctl(self.fd, termios.TIOCGWINSZ, b"\x00" * 8)
            rows, cols = struct.unpack("hh", data[:4])
            if rows > 0 and cols > 0:
                self._size = (rows, cols)
        except Exception:
            pass
        try:
            size = os.get_terminal_size(sys.stdout.fileno())
            self._size = (size.lines, size.columns)
        except Exception:
            pass

    @property
    def rows(self) -> int:
        return self._size[0]

    @property
    def cols(self) -> int:
        return self._size[1]

    def write(self, data: str):
        os.write(sys.stdout.fileno(), data.encode("utf-8", errors="replace"))

    def set_cursor_visible(self, visible: bool):
        """Show or hide the hardware cursor; a no-op when it is already in that state."""
        if visible == self._cursor_visible:
            return
        self._cursor_visible = visible
        self.write(f"{CSI}?{'25h' if visible else '25l'}")

    def enter_alt_screen(self):
        # Mouse tracking like the original (tui-alt-screen: 1000+1006), so wheel
        # events reach the app and can scroll the transcript.
        # Mouse tracking like the original (tui-alt-screen: 1000+1006), so wheel
        # events reach the app and can scroll the transcript. The kitty keyboard
        # protocol makes modified keys unambiguous: without it a terminal reports
        # shift+enter as a plain Enter.
        self.write(
            f"{CSI}?1049h{CSI}?25l{CSI}?1000h{CSI}?1002h{CSI}?1003h{CSI}?1006h{KITTY_KEYBOARD_REQUEST}"
        )

    def exit_alt_screen(self):
        self.write(f"{KITTY_KEYBOARD_POP}{CSI}?1006l{CSI}?1003l{CSI}?1002l{CSI}?1000l{CSI}?25h{CSI}?1049l")

# Logo & path helpers --------------------------------------------------------

CORAL = (228, 138, 122)
BLUE = (79, 142, 179)
YELLOW = (234, 182, 93)


def _osc8_link(styled: str, raw_path: str, cwd: str) -> str:
    """Port of render-utils linkPath: OSC 8 hyperlink around a styled path."""
    from urllib.parse import quote

    abs_path = raw_path if os.path.isabs(raw_path) else os.path.join(cwd, raw_path)
    url = "file://" + quote(os.path.abspath(abs_path))
    return f"\x1b]8;;{url}\x07{styled}\x1b]8;;\x07"


def _strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[\x20-\x2f]*[\x30-\x3f]*[@-~]|\x1b\][^\x07]*\x07|\x1b[@-Z\\-_]", "", text)


def _osc8_link_at_column(line: str, column: int) -> Optional[str]:
    """The OSC 8 hyperlink covering visible column `column`, or None.

    Port of getOsc8LinkAtColumn: walk the styled line, track the link opened by
    each OSC 8 sequence, and report the link active at the column. Every
    printable character counts as one cell, matching visible_width.
    """
    active_url: Optional[str] = None
    col = 0
    i = 0
    n = len(line)
    while i < n:
        if line[i] == "\x1b":
            m = _ESCAPE_RE.match(line, i)
            if m:
                seq = m.group(0)
                if seq.startswith("\x1b]8;"):
                    body = seq[4:]
                    if body.endswith("\x07") or body.endswith("\\"):
                        body = body[:-1]
                    url = body.split(";", 1)[1] if ";" in body else ""
                    active_url = url or None
                i = m.end()
                continue
        if col == column:
            return active_url
        col += 1
        i += 1
    return None


def _kitty_support() -> bool:
    if os.environ.get("KITTY_WINDOW_ID"):
        return True
    return os.environ.get("TERM_PROGRAM", "").lower() == "kitty"


def _image_size(data: bytes) -> Tuple[int, int]:
    """(width, height) in pixels for PNG, JPEG, GIF and WebP; (0, 0) otherwise.

    Header-only parsing, no decoding: the kitty path re-encodes the bytes it is
    given and only needs the dimensions to scale the placement to cells.
    """
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        if len(data) < 24:
            return 0, 0
        return struct.unpack(">II", data[16:24])
    if data[:2] == b"\xff\xd8":
        return _jpeg_size(data)
    if data[:6] in (b"GIF87a", b"GIF89a"):
        if len(data) < 10:
            return 0, 0
        return struct.unpack("<HH", data[6:10])
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return _webp_size(data)
    return 0, 0


def _jpeg_size(data: bytes) -> Tuple[int, int]:
    i = 2
    n = len(data)
    while i + 1 < n:
        if data[i] != 0xFF:
            i += 1
            continue
        j = i
        while j < n and data[j] == 0xFF:
            j += 1  # fill bytes before the marker
        if j >= n:
            break
        marker = data[j]
        i = j + 1
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            continue  # markers without a segment
        if i + 2 > n:
            break
        seg_len = struct.unpack(">H", data[i : i + 2])[0]
        # Start-of-frame markers carry the dimensions; C4/C8/CC are JPEG-LS/huffman
        # variants without them.
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            if i + 7 > n:
                break
            height, width = struct.unpack(">HH", data[i + 3 : i + 7])
            return width, height
        i += seg_len
    return 0, 0


def _webp_size(data: bytes) -> Tuple[int, int]:
    # VP8X: extended format, canvas size minus one, 24-bit LE at chunk+12.
    if data[12:16] == b"VP8X" and len(data) >= 30:
        w = int.from_bytes(data[24:27], "little") + 1
        h = int.from_bytes(data[27:30], "little") + 1
        return w, h
    # VP8 : lossy, 3-byte sync code then 14-bit LE width/height.
    if data[12:16] == b"VP8 " and len(data) >= 30:
        # Frame starts at offset 20: 3-byte sync code, then 16-bit LE width/height
        # whose low 14 bits are the dimensions.
        w = struct.unpack("<H", data[23:25])[0] & 0x3FFF
        h = struct.unpack("<H", data[25:27])[0] & 0x3FFF
        return w, h
    # VP8L: lossless, signature byte 0x2f then 14-bit LE dimensions.
    if data[12:16] == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
        bits = int.from_bytes(data[21:25], "little")
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    return 0, 0


def _kitty_transmit(image_id: int, b64: str, cols: int, rows: int) -> str:
    """Transmit image bytes with the display size, chunked per the protocol.

    Mirrors the node build's encodeKitty: the first chunk carries the full
    parameter set, continuations only m. m=1 marks "more chunks follow"; the
    last chunk (m=0) completes the image.
    """
    parts = []
    chunk = 4096
    first = True
    for i in range(0, len(b64), chunk):
        piece = b64[i : i + chunk]
        last = i + chunk >= len(b64)
        if first:
            head = f"\x1b_Ga=T,f=100,q=2,C=1,c={cols},r={rows},i={image_id},m={0 if last else 1};"
            parts.append(head + piece + "\x1b\\")
            first = False
        else:
            parts.append(f"\x1b_Gm={0 if last else 1};{piece}\x1b\\")
    return "".join(parts)


def _kitty_place(image_id: int, cols: int, rows: int, hidden_top: int, visible_rows: int, px_height: int) -> str:
    """Placement-only escape (a=p), cropped to the rows visible in the viewport.

    Port of the reference's cropKittyImageLine. In the kitty protocol x/y/w/h select a
    source rectangle in pixels and c/r give the display size in cells; here only a
    vertical crop is needed, so y is the source top edge and h its height. With nothing
    hidden and no rows cut this is the plain placement.
    """
    params = [f"i={image_id}", f"c={cols}", f"r={visible_rows}", "C=1", "q=2", "a=p"]
    if px_height > 0 and rows > 0 and (hidden_top > 0 or visible_rows < rows):
        source_y = (px_height * hidden_top) // rows
        source_end = -(-(px_height * (hidden_top + visible_rows)) // rows)
        source_h = max(1, min(px_height, source_end) - source_y)
        params.append(f"y={source_y}")
        params.append(f"h={source_h}")
    return "\x1b_G" + ",".join(params) + "\x1b\\"


def _viewport_image_placements(placements: dict, start: int, n_startup: int, transcript_height: int) -> dict:
    """Map frame rows to the image placements that start on them, cropped to the viewport.

    `placements` maps a transcript line to [(image_id, cols, rows)]; `start` is the
    viewport's first row in the combined startup+transcript list. An image anchored
    above the visible top shows its bottom slice, one running past the bottom is cut
    there, and fully off-screen images are dropped. Returns
    {frame_row: [(image_id, cols, rows, hidden_top, visible_rows)]}.
    """
    result: dict = {}
    for trans_line, plist in placements.items():
        for image_id, cols, rows in plist:
            anchor_row = trans_line + n_startup - start
            top = max(0, anchor_row)
            bottom = min(transcript_height, anchor_row + rows)
            if bottom <= top:
                continue
            result.setdefault(top, []).append((image_id, cols, rows, top - anchor_row, bottom - top))
    return result


# Chrome for the selector overlays: title, notice and hint per kind, taken from the
# reference's selector components.
_OVERLAY_TITLES = {
    "model": {"notice": "Only showing models from configured providers. Use /login to add providers.",
              "hint": "  Enter to select · Ctrl+S to set as default · Escape/Ctrl+C to cancel"},
    "thinking": {"title": "Thinking Level",
                 "subtitle": "Shift+Tab cycles thinking levels in-session",
                 "hint": "  Enter to select · Ctrl+S to set as default · Escape/Ctrl+C to cancel"},
    "settings": {"title": "Settings",
                 "hint": "  Type to search · enter to change · escape/ctrl+c to cancel"},
    "trust": {"title": "Project trust", "hint": "  Enter to choose · Escape/Ctrl+C to cancel"},
    "sessions": {"title": "Resume session", "hint": "  type to filter · Enter to resume · Escape/Ctrl+C to cancel"},
}

def _distinct_model_name(model_id: str, name: str) -> Optional[str]:
    """A model's display name when it says something the id does not already say."""
    if not name:
        return None
    id_words = re.split(r"[-_./ ]+", model_id.lower())
    tokens = {word for word in id_words if word}
    compact = "".join(id_words)

    def covered(word: str) -> bool:
        return word in tokens or (len(word) > 1 and word in compact)

    name_words = [word for word in re.split(r"[-_./ ]+", name.lower()) if word]
    return None if all(covered(word) for word in name_words) else name


class _PendingResult:
    """Empty stand-in passed to renderResult while a tool is still running."""

    content: List = []
    details = None
    is_error = False


class _PreviewSignal:
    """AbortSignal look-alike backed by a threading.Event (tools check `.aborted`)."""

    def __init__(self, event):
        self._event = event

    @property
    def aborted(self) -> bool:
        return self._event.is_set()

def _message_content_text(message: dict) -> str:
    """Join the text blocks of a message (or custom_message) content."""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "".join(
        block.get("text", "") if isinstance(block, dict) else getattr(block, "text", "")
        for block in content
        if (block.get("type") if isinstance(block, dict) else getattr(block, "type", None)) == "text"
    )

# Loader animation frames (port of tau-tui components/loader.ts DEFAULT_FRAMES).
SPINNER_FRAMES = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]

_THINKING_DESCRIPTIONS = {
    "off": "No reasoning",
    "minimal": "Very brief reasoning (~1k tokens)",
    "low": "Light reasoning (~2k tokens)",
    "medium": "Moderate reasoning (~8k tokens)",
    "high": "Deep reasoning (~16k tokens)",
    "xhigh": "Extra-high reasoning (~32k tokens)",
    "max": "Maximum reasoning",
}


def format_bytes(count) -> str:
    value = float(count)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024


def tau_logo_lines() -> Tuple[str, str]:
    """Port of tau-logo.ts: four half-block cells in fixed brand colors.

    Each cell shows two square pixels; the half blocks carry their second pixel
    as the background color (the stem pixel over the bar's blue, the foot pixel
    over the stem's blue).
    """
    reset = "\x1b[0m"

    def fg(rgb):
        return f"\x1b[38;2;{rgb[0]};{rgb[1]};{rgb[2]}m"

    def bg(rgb):
        return f"\x1b[48;2;{rgb[0]};{rgb[1]};{rgb[2]}m"

    top = f"{fg(CORAL)}▀{reset}{fg(CORAL)}{bg(BLUE)}▀{reset}{fg(CORAL)}▀{reset}{fg(CORAL)}▀{reset}"
    bottom = f" {fg(YELLOW)}{bg(BLUE)}▄{reset}{fg(YELLOW)}▄{reset} "
    return top, bottom


def format_cwd_for_footer(cwd: str) -> str:
    """Port of footer.ts formatCwdForFooter: shorten home to ~."""
    home = os.path.expanduser("~")
    if not home:
        return cwd
    resolved_cwd = os.path.realpath(os.path.abspath(cwd))
    resolved_home = os.path.realpath(home)
    relative = os.path.relpath(resolved_cwd, resolved_home)
    if relative == ".":
        relative = ""
    inside = relative == "" or (
        relative != ".." and not relative.startswith(".." + os.sep) and not os.path.isabs(relative)
    )
    if not inside:
        return cwd
    return "~" if relative == "" else f"~{os.sep}{relative}"


def shorten_home_path(path: str) -> str:
    """Port of utils/paths.ts shortenHomePath."""
    home = os.path.expanduser("~")
    if not home or not os.path.isabs(path):
        return path
    resolved = os.path.abspath(path)
    resolved_home = os.path.abspath(home)
    if not (resolved == resolved_home or resolved.startswith(resolved_home + os.sep)):
        return path
    relative = os.path.relpath(resolved, resolved_home)
    return "~" if relative == "." else f"~{os.sep}{relative}"
def _get_field(obj, *names):
    """Read a field from a dict (any of `names`) or an object attribute (camel or snake)."""
    if isinstance(obj, dict):
        for name in names:
            if name in obj:
                return obj[name]
        return None
    for name in names:
        value = getattr(obj, name, None)
        if value is not None:
            return value
        snake = re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()
        value = getattr(obj, snake, None)
        if value is not None:
            return value
    return None

# Key parsing ----------------------------------------------------------------

# Kitty keyboard protocol (https://sw.kovidgoyal.net/kitty/keyboard-protocol/).
# The app asks for it on startup (flag 1, disambiguate escape codes) so modified
# keys arrive as CSI u instead of colliding with plain Enter/Tab/Escape.
KITTY_KEYBOARD_REQUEST = "\x1b[>1u"
KITTY_KEYBOARD_POP = "\x1b[<u"

# Modifier bits inside a CSI u sequence, and the caps/num lock bits the protocol
# ORs into the modifier field.
MOD_SHIFT = 1
MOD_ALT = 2
MOD_CTRL = 4
MOD_SUPER = 8
MOD_LOCK_MASK = 64 + 128

# Keys the protocol reports by identifier instead of as text. The values are the
# functional key codes tau's reference uses (negative), so keypad and navigation
# keys map onto the same names as their legacy sequences.
CSI_U_ARROWS = {1: "up", 2: "down", 3: "right", 4: "left"}
CSI_U_FUNCTIONAL = {
    -10: "delete",
    -11: "insert",
    -12: "pageup",
    -13: "pagedown",
    -14: "home",
    -15: "end",
}
# Kitty keeps functional keys in this private use area; the keypad and the
# navigation block live there.
KITTY_PUA_START = 57344
KITTY_PUA_END = 63743
KITTY_PUA_KEYS = {
    57399: "0", 57400: "1", 57401: "2", 57402: "3", 57403: "4",
    57404: "5", 57405: "6", 57406: "7", 57407: "8", 57408: "9",
    57409: ".", 57410: "/", 57411: "*", 57412: "-", 57413: "+",
    57414: "enter", 57415: "=", 57416: ",",
    57417: CSI_U_ARROWS[4], 57418: CSI_U_ARROWS[3], 57419: CSI_U_ARROWS[1], 57420: CSI_U_ARROWS[2],
    57421: "pageup", 57422: "pagedown", 57423: "home", 57424: "end",
    57425: "insert", 57426: "delete",
}


def _csi_u_key(params: str) -> Tuple[str, dict]:
    """Decode `CSI code[:shifted[:base]][;modifier[:event]]u`.

    Returns ("ignore", {}) for key repeat and release events, which the port has
    no bindings for.
    """
    fields = params.split(";")
    head = fields[0].split(":")
    try:
        codepoint = int(head[0])
    except ValueError:
        return ("unknown", {"final": "u", "params": params})

    modifier = 0
    event = 1
    if len(fields) > 1:
        sub = fields[1].split(":")
        try:
            modifier = int(sub[0]) - 1
        except ValueError:
            modifier = 0
        if len(sub) > 1 and sub[1]:
            try:
                event = int(sub[1])
            except ValueError:
                event = 1
    if event != 1:
        return ("ignore", {})

    modifier &= ~MOD_LOCK_MASK
    shift = bool(modifier & MOD_SHIFT)
    alt = bool(modifier & MOD_ALT)
    ctrl = bool(modifier & MOD_CTRL)

    if KITTY_PUA_START <= codepoint <= KITTY_PUA_END:
        key = KITTY_PUA_KEYS.get(codepoint)
        if key is None:
            return ("ignore", {})
        if key in CSI_U_ARROWS.values() or key in CSI_U_FUNCTIONAL.values():
            return (key, {"modifiers": modifier})
        return ("char", {"char": key})

    if codepoint == 27:
        return ("escape", {})
    if codepoint == 9:
        return ("shift+tab", {}) if shift else ("tab", {})
    if codepoint == 13:
        if shift:
            return ("shift+enter", {})
        if alt:
            return ("alt+enter", {})
        return ("enter", {})
    if codepoint == 127:
        return ("backspace", {})
    if ctrl and 32 <= codepoint <= 126:
        # The port names control keys "ctrl+" + the letter, e.g. ctrl+c for 99.
        return ("ctrl+" + chr(codepoint), {})
    if alt and 32 <= codepoint <= 126:
        return ("alt+" + chr(codepoint), {})
    if codepoint < 32 or codepoint > 0x10FFFF:
        return ("ignore", {})
    return ("char", {"char": chr(codepoint)})


class KeyParser:
    """Parses a byte buffer into key events. Returns (key, rest_buffer)."""

    def __init__(self):
        self.buffer = ""

    def feed(self, text: str):
        self.buffer += text

    def next_key(self) -> Optional[Tuple[str, dict]]:
        buf = self.buffer
        if not buf:
            return None
        ch = buf[0]
        # Control characters
        if ch == "\r":
            # Could be Enter, or Alt+Enter (ESC already consumed) -> plain Enter
            self.buffer = buf[1:]
            return ("enter", {})
        if ch == "\n":
            self.buffer = buf[1:]
            return ("newline", {})  # Ctrl+J
        if ch == "\t":
            self.buffer = buf[1:]
            return ("tab", {})
        if ch == "\x7f" or ch == "\x08":
            self.buffer = buf[1:]
            return ("backspace", {})
        if ch == "\x1b":
            if len(buf) == 1:
                return None  # incomplete, wait for more
            if buf[1] == "\r":
                self.buffer = buf[2:]
                return ("alt+enter", {})
            if buf[1] == "[" or buf[1] == "O":
                return self._parse_csi(buf)
            if buf[1] == "[":
                return self._parse_csi(buf)
            if buf[1] in "O":
                return self._parse_csi(buf)
            if buf[1] in "]*_PX^":
                # String sequences (OSC/APC/DCS/...): terminals answer these with
                # BEL- or ST-terminated replies (kitty graphics errors, cursor
                # reports). Consume them whole; leaking the payload types it into
                # the editor as text.
                if not self._parse_string_sequence(buf):
                    return None  # unterminated so far, wait for more
                return self.next_key()
            # Alt+<char>
            self.buffer = buf[2:]
            if buf[1] == "\x7f":
                return ("delete_word_left", {})
            return ("alt+" + buf[1], {})
        if ord(ch) < 32:
            self.buffer = buf[1:]
            return ("ctrl+" + chr(ord(ch) + 96), {})
        # Printable: the caller decodes UTF-8 before feeding, so one code point is one
        # character here. Counting bytes would swallow the characters that follow.
        self.buffer = buf[1:]
        return ("char", {"char": ch})

    def _parse_string_sequence(self, buf: str) -> bool:
        # buf starts with ESC followed by ] _ P X ^ etc. Ends at BEL or ST (ESC \).
        # True when consumed, False while unterminated (wait for more input).
        i = 2
        while i < len(buf):
            if buf[i] == "\x07":
                self.buffer = buf[i + 1 :]
                return True
            if buf[i] == "\x1b":
                if i + 1 >= len(buf):
                    return False  # ST may be split across reads
                if buf[i + 1] == "\\":
                    self.buffer = buf[i + 2 :]
                    return True
                # An ESC inside a string sequence is malformed; resync on it.
                self.buffer = buf[i:]
                return True
            i += 1
        return False

    def _parse_csi(self, buf: str) -> Optional[Tuple[str, dict]]:
        # buf starts with ESC [ or ESC O
        if buf[2:3] == "<":
            # SGR mouse sequence: ESC [ < btn;col;row (M=press, m=release)
            i = 3
            while i < len(buf) and buf[i] not in "Mm":
                i += 1
            if i >= len(buf):
                return None  # incomplete
            final = buf[i]
            params = buf[3:i]
            self.buffer = buf[i + 1 :]
            try:
                parts = [int(p) for p in params.split(";")]
            except ValueError:
                parts = []
            button = parts[0] if parts else -1
            col = parts[1] if len(parts) > 1 else 0
            row = parts[2] if len(parts) > 2 else 0
            info = {"button": button, "col": col, "row": row}
            if final == "m":
                return ("mouse_release", info)
            if button in (64, 65):
                return ("wheel_up" if button == 64 else "wheel_down", info)
            if button & 32:
                # Motion keeps the upper-case M and marks itself with bit 5 (32):
                # 3 is hover with no button down, 0-2 a drag of that button.
                info["button"] = button & 3
                return ("mouse_motion", info)
            return ("mouse_press", info)
        # CSI parameter and intermediate bytes are 0x20-0x3F, which includes the
        # ">" of a keyboard-protocol request and the "?" of a terminal's reply.
        # Consuming them keeps those sequences out of the editor.
        start = 2
        i = 2
        while i < len(buf) and 0x20 <= ord(buf[i]) <= 0x3F:
            i += 1
        if i >= len(buf):
            return None  # incomplete
        params = buf[start:i]
        final = buf[i]
        self.buffer = buf[i + 1 :]
        parts = params.split(";") if params else []
        modifiers = 0
        if len(parts) >= 2:
            try:
                modifiers = int(parts[1]) - 1
            except ValueError:
                modifiers = 0
        if final == "A":
            return ("up", {"modifiers": modifiers})
        if final == "B":
            return ("down", {"modifiers": modifiers})
        if final == "C":
            return ("right", {"modifiers": modifiers})
        if final == "D":
            return ("left", {"modifiers": modifiers})
        if final == "^":
            # ctrl+home / ctrl+end: the reference keys.ts maps \x1b[7^ and \x1b[8^.
            if params.startswith("7"):
                return ("home", {"modifiers": 4})
            if params.startswith("8"):
                return ("end", {"modifiers": 4})
        if final == "H":
            return ("home", {"modifiers": modifiers})
        if final == "F":
            return ("end", {"modifiers": modifiers})
        if final == "~":
            tilde_mods = 0
            if len(parts) >= 2:
                try:
                    tilde_mods = int(parts[1]) - 1
                except ValueError:
                    pass
            if params.startswith("1") or params.startswith("7"):
                return ("home", {"modifiers": tilde_mods})
            if params.startswith("4") or params.startswith("8"):
                return ("end", {"modifiers": tilde_mods})
            if params.startswith("3"):
                return ("delete", {})
            if params.startswith("5"):
                return ("pageup", {})
            if params.startswith("6"):
                return ("pagedown", {})
            if params.startswith("2") and "2" in params:
                # shift+enter style: ESC[27;2;13~
                return ("shift+enter", {})
            return ("shift+tab", {})
        if final == "P":
            return ("f1", {})
        if final == "u":
            return _csi_u_key(params)
        if final == "Z":
            return ("shift+tab", {})
        if final == "P":
            return ("f1", {})
        return ("unknown", {"final": final, "params": params})


# Editor ---------------------------------------------------------------------


class Editor:
    # Keybindings follow the micro editor's defaults (navigation and text
    # operations); tau's own bindings (ctrl+c/ctrl+d/ctrl+x) take precedence
    # where they collide.
    def __init__(self):
        self.lines: List[str] = [""]
        self.row = 0
        self.col = 0
        self.sel_anchor: Optional[Tuple[int, int]] = None
        self._undo: List[Tuple[List[str], int, int]] = []
        self._redo: List[Tuple[List[str], int, int]] = []
        self._clipboard: List[str] = []
        # Columns per visual row, as the frame draws them; 0 means "no wrapping known",
        # which keeps up/down on logical lines only.
        self.wrap_width = 0
        # Sticky column: the visual column a clamped vertical move carried away,
        # restored by the next vertical move that can fit it.
        self._preferred_visual_col: Optional[int] = None

    def text(self) -> str:
        return "\n".join(self.lines)

    def set_text(self, text: str) -> None:
        self._mutate()
        self.lines = text.split("\n") or [""]
        self.row = len(self.lines) - 1
        self.col = len(self.lines[self.row])
        self.sel_anchor = None

    # -- undo/redo

    def _state(self) -> Tuple[List[str], int, int]:
        return ([line for line in self.lines], self.row, self.col)

    def _restore(self, state) -> None:
        self.lines, self.row, self.col = state[0], state[1], state[2]
        self.sel_anchor = None
        self._preferred_visual_col = None

    def _mutate(self) -> None:
        self._undo.append(self._state())
        if len(self._undo) > 200:
            self._undo.pop(0)
        self._redo.clear()
        self._preferred_visual_col = None

    def undo(self) -> None:
        if not self._undo:
            return
        self._redo.append(self._state())
        self._restore(self._undo.pop())

    def redo(self) -> None:
        if not self._redo:
            return
        self._undo.append(self._state())
        self._restore(self._redo.pop())

    # -- selection

    def has_selection(self) -> bool:
        return self.sel_anchor is not None and self.sel_anchor != (self.row, self.col)

    def _sel_bounds(self) -> Tuple[Tuple[int, int], Tuple[int, int]]:
        anchor = self.sel_anchor or (self.row, self.col)
        caret = (self.row, self.col)
        return (min(anchor, caret), max(anchor, caret))

    def selected_text(self) -> str:
        if not self.has_selection():
            return ""
        (r0, c0), (r1, c1) = self._sel_bounds()
        if r0 == r1:
            return self.lines[r0][c0:c1]
        parts = [self.lines[r0][c0:]]
        parts.extend(self.lines[r0 + 1 : r1])
        parts.append(self.lines[r1][:c1])
        return "\n".join(parts)

    def delete_selection(self) -> str:
        if not self.has_selection():
            return ""
        self._mutate()
        (r0, c0), (r1, c1) = self._sel_bounds()
        text = self.selected_text()
        if r0 == r1:
            self.lines[r0] = self.lines[r0][:c0] + self.lines[r0][c1:]
        else:
            self.lines[r0] = self.lines[r0][:c0] + self.lines[r1][c1:]
            del self.lines[r0 + 1 : r1 + 1]
        self.row, self.col = r0, c0
        self.sel_anchor = None
        return text

    def select_all(self) -> None:
        self.sel_anchor = (0, 0)
        self.row = len(self.lines) - 1
        self.col = len(self.lines[self.row])
        self._preferred_visual_col = None

    def _start_move(self, extend: bool) -> None:
        if extend:
            if self.sel_anchor is None:
                self.sel_anchor = (self.row, self.col)
        else:
            self.sel_anchor = None

    def _set_col(self, col: int) -> None:
        """Set the caret column and forget any sticky visual column (the reference's
        setCursorCol): every non-vertical move resets it."""
        self.col = col
        self._preferred_visual_col = None

    # -- basic movement

    def insert(self, ch: str):
        self._mutate()
        if self.has_selection():
            self.delete_selection()
        line = self.lines[self.row]
        self.lines[self.row] = line[: self.col] + ch + line[self.col :]
        self.col += len(ch)

    def insert_newline(self):
        self._mutate()
        if self.has_selection():
            self.delete_selection()
        line = self.lines[self.row]
        rest = line[self.col :]
        self.lines[self.row] = line[: self.col]
        self.lines.insert(self.row + 1, rest)
        self.row += 1
        self.col = 0

    def backspace(self):
        self._mutate()
        if self.delete_selection():
            return
        if self.col > 0:
            line = self.lines[self.row]
            self.lines[self.row] = line[: self.col - 1] + line[self.col :]
            self.col -= 1
        elif self.row > 0:
            prev = self.lines[self.row - 1]
            self.col = len(prev)
            self.lines[self.row - 1] = prev + self.lines[self.row]
            self.lines.pop(self.row)
            self.row -= 1

    def delete_forward(self):
        self._mutate()
        if self.delete_selection():
            return
        line = self.lines[self.row]
        if self.col < len(line):
            self.lines[self.row] = line[: self.col] + line[self.col + 1 :]
        elif self.row < len(self.lines) - 1:
            self.lines[self.row] = line + self.lines[self.row + 1]
            self.lines.pop(self.row + 1)

    def delete_word_left(self):
        self._mutate()
        if self.delete_selection():
            return
        line = self.lines[self.row]
        i = self.col
        while i > 0 and line[i - 1] in " \t":
            i -= 1
        while i > 0 and line[i - 1] not in " \t":
            i -= 1
        if i == self.col:
            return
        self.lines[self.row] = line[:i] + line[self.col:]
        self.col = i

    def cut_line(self):
        # micro's ctrl+k: cut the current line (or the selection) into the clipboard.
        self._mutate()
        if self.has_selection():
            self._clipboard = self.selected_text().split("\n")
            self.delete_selection()
            return
        self._clipboard = [self.lines.pop(self.row)]
        if not self.lines:
            self.lines = [""]
        if self.row >= len(self.lines) and self.row > 0:
            self.row -= 1
        self.col = 0
        self.sel_anchor = None

    def move_line_up(self):
        if self.row == 0:
            return
        self._mutate()
        self.lines[self.row - 1], self.lines[self.row] = self.lines[self.row], self.lines[self.row - 1]
        self.row -= 1
        self.col = min(self.col, len(self.lines[self.row]))
        self.sel_anchor = None

    def move_line_down(self):
        if self.row >= len(self.lines) - 1:
            return
        self._mutate()
        self.lines[self.row + 1], self.lines[self.row] = self.lines[self.row], self.lines[self.row + 1]
        self.row += 1
        self.col = min(self.col, len(self.lines[self.row]))
        self.sel_anchor = None

    def paste(self, text: Optional[str] = None):
        source = text if text else ("\n".join(self._clipboard) if self._clipboard else "")
        if not source:
            return
        self._mutate()
        self.delete_selection()
        lines = source.split("\n")
        cur = self.lines[self.row]
        head, tail = cur[: self.col], cur[self.col :]
        if len(lines) == 1:
            # One line splices into the cursor position; emitting a second line here
            # duplicated the pasted text.
            self.lines[self.row] = head + lines[0] + tail
            self.col = len(head) + len(lines[0])
        else:
            self.lines[self.row : self.row + 1] = [head + lines[0], *lines[1:-1], lines[-1] + tail]
            self.row += len(lines) - 1
            self.col = len(lines[-1])
        self.sel_anchor = None

    def move_left(self, extend: bool = False):
        self._start_move(extend)
        if self.col > 0:
            self._set_col(self.col - 1)
        elif self.row > 0:
            self.row -= 1
            self._set_col(len(self.lines[self.row]))

    def move_right(self, extend: bool = False):
        self._start_move(extend)
        if self.col < len(self.lines[self.row]):
            self._set_col(self.col + 1)
        elif self.row < len(self.lines) - 1:
            self.row += 1
            self._set_col(0)
        else:
            # At the very end: remember the visual column so a later vertical move can
            # restore it (the reference sets preferredVisualCol here).
            vls = self._visual_lines()
            i = self._find_visual_line_at(vls, self.row, self.col)
            self._preferred_visual_col = self.col - vls[i][1]

    def _visual_lines(self) -> List[Tuple[int, int, int]]:
        """(logical row, start col, char length) per drawn row at the current wrap width.
        With wrap_width 0 (nothing rendered yet) each logical line is one row."""
        vls: List[Tuple[int, int, int]] = []
        for i, line in enumerate(self.lines):
            if self.wrap_width and line and _visible_width(line) > self.wrap_width:
                for text, start in _split_wrappable_spans(line, _visible_width, self.wrap_width):
                    vls.append((i, start, len(text)))
            else:
                vls.append((i, 0, len(line)))
        return vls

    def _find_visual_line_at(self, vls: List[Tuple[int, int, int]], row: int, col: int) -> int:
        """Index of the drawn row holding a logical position. A row that is not the last
        of its logical line cannot hold the caret at its end; the last one can."""
        for i, (r, start, length) in enumerate(vls):
            if r != row:
                continue
            offset = col - start
            last_of_line = i == len(vls) - 1 or vls[i + 1][0] != r
            if offset >= 0 and (offset < length or (last_of_line and offset == length)):
                return i
        return len(vls) - 1

    def _vertical_move_column(self, current_visual_col: int, source_max: int, target_max: int) -> int:
        """Sticky-column rules for one vertical move: carry the visual column over, but
        clamp to the target row when it is too short, remembering the clamped-away column
        so the next vertical move restores it."""
        preferred = self._preferred_visual_col
        in_middle = current_visual_col < source_max
        target_too_short = target_max < current_visual_col
        if preferred is None or in_middle:
            if target_too_short:
                self._preferred_visual_col = current_visual_col
                return target_max
            self._preferred_visual_col = None
            return current_visual_col
        if target_too_short or target_max < preferred:
            return target_max
        result = preferred
        self._preferred_visual_col = None
        return result

    def _move_to_visual_line(self, vls: List[Tuple[int, int, int]], current_i: int, target_i: int) -> None:
        cur_row, cur_start, cur_len = vls[current_i]
        tgt_row, tgt_start, tgt_len = vls[target_i]
        current_visual_col = self.col - cur_start
        # Rows that are not the last of their logical line cannot host the caret at
        # their end, so their max visual column is one short of the row's length.
        cur_is_last = current_i == len(vls) - 1 or vls[current_i + 1][0] != cur_row
        source_max = cur_len if cur_is_last else max(0, cur_len - 1)
        tgt_is_last = target_i == len(vls) - 1 or vls[target_i + 1][0] != tgt_row
        target_max = tgt_len if tgt_is_last else max(0, tgt_len - 1)
        visual_col = self._vertical_move_column(current_visual_col, source_max, target_max)
        self.row = tgt_row
        self.col = min(tgt_start + visual_col, len(self.lines[tgt_row]))

    def move_up(self, extend: bool = False) -> bool:
        """One visual row up; False when the caret is already on the first one."""
        self._start_move(extend)
        vls = self._visual_lines()
        current = self._find_visual_line_at(vls, self.row, self.col)
        if current == 0:
            return False
        self._move_to_visual_line(vls, current, current - 1)
        return True

    def move_down(self, extend: bool = False) -> bool:
        """One visual row down; False when the caret is already on the last one."""
        self._start_move(extend)
        vls = self._visual_lines()
        current = self._find_visual_line_at(vls, self.row, self.col)
        if current >= len(vls) - 1:
            return False
        self._move_to_visual_line(vls, current, current + 1)
        return True

    def word_left(self, extend: bool = False):
        self._start_move(extend)
        while True:
            line = self.lines[self.row]
            i = self.col
            while i > 0 and line[i - 1] in " \t":
                i -= 1
            if i == 0:
                if self.row == 0:
                    return
                self.row -= 1
                self._set_col(len(self.lines[self.row]))
                continue
            while i > 0 and line[i - 1] not in " \t":
                i -= 1
            self._set_col(i)
            return

    def word_right(self, extend: bool = False):
        self._start_move(extend)
        while True:
            line = self.lines[self.row]
            i = self.col
            while i < len(line) and line[i] in " \t":
                i += 1
            if i >= len(line):
                if self.row >= len(self.lines) - 1:
                    return
                self.row += 1
                self._set_col(0)
                continue
            while i < len(line) and line[i] not in " \t":
                i += 1
            self._set_col(i)
            return

    def line_start(self, extend: bool = False):
        self._start_move(extend)
        self._set_col(0)

    def line_end(self, extend: bool = False):
        self._start_move(extend)
        self._set_col(len(self.lines[self.row]))

    def smart_home(self, extend: bool = False):
        self._start_move(extend)
        target = len(self.lines[self.row]) - len(self.lines[self.row].lstrip())
        self._set_col(0 if self.col == target else target)

    def doc_start(self, extend: bool = False):
        self._start_move(extend)
        self.row = 0
        self._set_col(0)

    def doc_end(self, extend: bool = False):
        self._start_move(extend)
        self.row = len(self.lines) - 1
        self._set_col(len(self.lines[self.row]))

    def para_up(self):
        self._start_move(False)
        i = self.row
        while i > 0 and self.lines[i].strip():
            i -= 1
        self.row = i
        self._set_col(0)

    def para_down(self):
        self._start_move(False)
        i = self.row
        while i < len(self.lines) - 1 and not self.lines[i + 1].strip():
            i += 1
        while i < len(self.lines) - 1 and self.lines[i + 1].strip():
            i += 1
        self.row = i
        self._set_col(0)

    def home(self):
        self.smart_home()

    def end(self):
        self.line_end()

    def clear(self):
        self.lines = [""]
        self.row = 0
        self.col = 0
        self.sel_anchor = None
        self._preferred_visual_col = None


# Transcript rendering -------------------------------------------------------


class TranscriptRenderer:
    def __init__(self, theme: Theme, show_thinking: bool = True):
        self.theme = theme
        self.show_thinking = show_thinking
        self._hidden_thinking_label = "Thinking..."
        self._results_by_id: dict = {}
        # Live edit previews and the ids of tool calls still running; the app owns both
        # and hands over the same objects so a preview landing repaints the block.
        self.previews: dict = {}
        self.running_calls: set = set()
        # Monotonic start times of running tool calls, keyed by call id; the app owns the
        # dict and hands the same object over so the shell row can show a live counter.
        self.call_started_at: dict = {}
        # Per-run clicks: whether that one thinking run is shown, keyed (message, run).
        self._thinking_overrides: dict = {}
        self._meta: List[Optional[dict]] = []
        self.cwd = os.getcwd()
        self.expanded = False
        self._streaming = False
        self._search_query: Optional[str] = None
        self._mermaid_cache: dict = {}
        self.cell_size: Tuple[float, float] = (10.0, 20.0)
        self._placements: dict = {}
        self._collected: List[Tuple[int, int, int, int]] = []
        self._image_data: dict = {}
        # Pixel size per image id, for cropping placements to the viewport.
        self._image_px: dict = {}
        self._image_ids: dict = {}
        self._next_image_id = 1

    def render_messages(self, messages: list, width: int, streaming: bool) -> List[str]:
        # Tool results render inline with their tool call (like the original's
        # ToolExecutionComponent), so index them by call id first.
        self._results_by_id = {}
        # Line metadata is rebuilt with the transcript: the click handler indexes it by
        # transcript line, so a stale copy from an earlier, differently shaped render
        # would send clicks to the wrong block.
        self._meta = []
        self._streaming = streaming
        self._placements = {}
        for msg in messages:
            role = msg.get("role") if isinstance(msg, dict) else getattr(msg, "role", None)
            if role == "toolResult":
                call_id = _get_field(msg, "toolCallId")
                if call_id:
                    self._results_by_id[call_id] = msg
        lines: List[str] = []
        for idx, msg in enumerate(messages):
            before = len(self._meta)
            self._collected = []
            rendered = self._render_message(msg, width, streaming, first=not lines, msg_index=idx)
            base = len(lines)
            lines.extend(rendered)
            for offset, image_id, cols, rows in self._collected:
                self._placements[base + offset] = [(image_id, cols, rows)]
            if len(self._meta) < before + len(rendered):
                self._meta.extend([None] * (before + len(rendered) - len(self._meta)))
        return lines

    def _render_message(self, msg, width: int, streaming: bool, first: bool = False, msg_index: int = 0) -> List[str]:
        role = msg.get("role") if isinstance(msg, dict) else getattr(msg, "role", None)
        if role == "system":
            return []
        if role == "user":
            return self._render_user(msg, width, first)
        if role == "assistant":
            return self._render_assistant(msg, width, streaming, msg_index)
        if role == "toolResult":
            # Rendered inline with the tool call block.
            return []
        if role in ("custom", "branchSummary", "compactionSummary", "bashExecution"):
            return self._render_custom(msg, width)
        return []

    def _plain_content(self, msg) -> str:
        content = msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", "")
        if isinstance(content, str):
            return content
        texts = []
        for block in content or []:
            btype = block.get("type") if isinstance(block, dict) else getattr(block, "type", None)
            if btype == "text":
                texts.append(block.get("text", "") if isinstance(block, dict) else getattr(block, "text", ""))
        return "\n".join(texts)

    def _render_user(self, msg, width: int, first: bool) -> List[str]:
        # Port of UserMessageComponent: markdown bubble with outputPad=1 and
        # paddingY=1, userMessageBg background, userMessageText foreground.
        text = self._plain_content(msg)
        t = self.theme
        out = []
        if not first:
            out.append("")
        out.append(self._bg_line("", width, "userMessageBg"))
        for line in text.split("\n") or [""]:
            for piece in _split_wrappable(line, _visible_width, max(1, width - 2)) or [""]:
                piece = piece.lstrip()
                filled = " " + piece
                styled = t.style(filled, bg="userMessageBg", fg="userMessageText")
                fill = t.bg("userMessageBg", " " * max(0, width - _visible_width(filled)))
                out.append(styled + fill)
        content = msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", [])
        if isinstance(content, list):
            for block in content:
                if _get_field(block, "type") == "image":
                    img_lines, specs = self._image_block_lines(block, width)
                    base = len(out)
                    out.extend(img_lines)
                    for image_id, cols, rows in specs:
                        self._collected.append((base, image_id, cols, rows))
        out.append(self._bg_line("", width, "userMessageBg"))
        # OSC 133 shell-integration zones around the message (port of the
        # UserMessageComponent zone markers).
        if out:
            out[0] = "\x1b]133;A\x07" + out[0]
            out[-1] = out[-1] + "\x1b]133;B\x07\x1b]133;C\x07"
        return out
    def _render_assistant(self, msg, width: int, streaming: bool, msg_index: int = 0) -> List[str]:
        # Port of AssistantMessageComponent: a spacer before the first visible block,
        # trimmed text, outputPad=1 horizontal padding, no vertical padding.
        content = msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", [])
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        out: List[str] = []
        metas: List[Optional[dict]] = []
        needs_spacer = True

        def push(line: str, meta: Optional[dict] = None):
            out.append(line)
            metas.append(meta)

        def add_spacer_if_needed():
            nonlocal needs_spacer
            if needs_spacer:
                push("")
                needs_spacer = False

        def add_markdown(rendered, meta: Optional[dict] = None):
            # `rendered` is already wrapped segment lines from _render_markdown.
            add_spacer_if_needed()
            for seg_line in rendered:
                joined = self._join_line(seg_line)
                push(" " + joined if joined else "", meta)

        i = 0
        run_index = 0
        while i < len(content or []):
            block = content[i]
            btype = block.get("type") if isinstance(block, dict) else getattr(block, "type", None)
            if btype == "text":
                text = block.get("text", "") if isinstance(block, dict) else getattr(block, "text", "")
                if text.strip():
                    add_markdown(self._render_markdown(text.strip(), width))
            elif btype == "thinking":
                thinking_blocks = []
                while i < len(content):
                    b = content[i]
                    bt = b.get("type") if isinstance(b, dict) else getattr(b, "type", None)
                    if bt != "thinking":
                        break
                    thinking = (b.get("thinking", "") if isinstance(b, dict) else getattr(b, "thinking", "")).strip()
                    if thinking:
                        thinking_blocks.append(thinking)
                    i += 1
                i -= 1
                if not thinking_blocks:
                    i += 1
                    continue
                current_run = run_index
                run_index += 1
                shown = self._thinking_overrides.get((msg_index, current_run), self.show_thinking)
                meta = {"kind": "thinking", "msg": msg_index, "run": current_run}
                if not shown:
                    # Hidden run: an italic label line (hiddenThinkingLabel default "Thinking...").
                    add_spacer_if_needed()
                    label = self.theme.italic(self.theme.fg("thinkingText", self._hidden_thinking_label))
                    push(" " + label, meta)
                else:
                    add_markdown(
                        self._render_markdown("\n\n".join(thinking_blocks), width, fg="thinkingText", italic=True),
                        meta=meta,
                    )
                needs_spacer = True
            elif btype == "toolCall":
                block_lines, block_images = self._render_tool_block(block, width)
                base = len(out)
                out.extend(block_lines)
                metas.extend([None] * len(block_lines))
                for offset, image_id, cols, rows in block_images:
                    self._collected.append((base + offset, image_id, cols, rows))
                needs_spacer = True
            i += 1

        # Stop-reason notices (port of the length/aborted/error branches).
        t = self.theme
        stop_reason = _get_field(msg, "stopReason")
        has_tool_calls = any(
            (b.get("type") if isinstance(b, dict) else getattr(b, "type", None)) == "toolCall" for b in content or []
        )
        if stop_reason == "length":
            push("")
            push(" " + t.fg("error", "Response was truncated before completion."))
        elif not has_tool_calls and stop_reason in ("aborted", "error"):
            error_message = _get_field(msg, "errorMessage")
            if stop_reason == "aborted":
                text = error_message if error_message and error_message != "Request was aborted" else "Operation aborted"
            else:
                text = f"Error: {error_message or 'Unknown error'}"
            push("")
            push(" " + t.fg("error", text))
        self._meta.extend(metas)
        # OSC 133 shell-integration zones around the message.
        if out:
            out[0] = "\x1b]133;A\x07" + out[0]
            out[-1] = out[-1] + "\x1b]133;B\x07\x1b]133;C\x07"
        return out
    # -- tool call blocks

    def _diff_lines(self, diff_text: str) -> List[str]:
        t = self.theme
        out = []
        for line in diff_text.split("\n")[:40]:
            if line.startswith("+"):
                out.append(t.fg("success", line))
            elif line.startswith("-"):
                out.append(t.fg("error", line))
            elif line.startswith("@") or line.startswith("---") or line.startswith("+++"):
                out.append(t.fg("dim", line))
            else:
                out.append(t.fg("muted", line))
        return out

    def _bg_line(self, text: str, width: int, bg_token: str) -> str:
        """Port of Box.applyBg: pad to width, then apply the background."""
        filled = text + " " * max(0, width - _visible_width(text))
        return self.theme.bg(bg_token, filled)

    def _render_tool_block(self, block, width: int) -> List[str]:
        """Port of ToolExecutionComponent: spacer, then a padded Box whose background
        reflects state (pending while streaming, success/error once the result lands)."""
        t = self.theme
        call_id = block.get("id") if isinstance(block, dict) else getattr(block, "id", None)
        name = block.get("name", "") if isinstance(block, dict) else getattr(block, "name", "")
        args = block.get("arguments", {}) if isinstance(block, dict) else getattr(block, "arguments", {})
        if not isinstance(args, dict):
            args = {}
        result = self._results_by_id.get(call_id)

        bg_token = "toolPendingBg"
        if result is not None:
            is_error = bool(_get_field(result, "isError"))
            bg_token = "toolErrorBg" if is_error else "toolSuccessBg"

        context = {
            "cwd": self.cwd,
            "expanded": self.expanded,
            "execution_started": result is None and call_id in self.running_calls,
            "preview": self.previews.get(call_id, {}).get("preview") if result is None else None,
            # While the model is still streaming the arguments, a key that has not
            # arrived yet is not missing: it is unfinished.
            "arguments_final": result is not None or call_id in self.running_calls,
        }
        # A multi-line command (heredocs, chained lines) arrives as one string; split
        # into frame lines, then wrap each over words: call lines are the one place
        # the frame writer would otherwise cut mid-word at the right edge.
        content_lines = []
        for raw in self._format_tool_call_line(name, args, context).split("\n"):
            content_lines.extend(_wrap_tool_line(raw, max(1, width - 2)))
        if name == "edit" and result is not None and not is_error:
            details = _get_field(result, "details") or {}
            diff_text = details.get("diff") if isinstance(details, dict) else getattr(details, "diff", None)
            if diff_text:
                content_lines.extend(self._diff_lines(diff_text))
        if result is not None:
            content_lines.extend(self._format_tool_result_lines(name, args, result))
        elif self._partial_result_lines(name, args):
            # Tools that render a placeholder while running ("Editing...", "Reading...").
            content_lines.extend(self._partial_result_lines(name, args))
        started_at = self.call_started_at.get(call_id)
        if result is None and name == "bash" and started_at is not None:
            # The reference's shell timer: a live counter under the running command,
            # rounded to whole seconds, until the result lands and "Took 4.2s" takes over.
            elapsed_ms = round(time.monotonic() - started_at) * 1000
            content_lines.append("")
            content_lines.append(t.fg("muted", f"Elapsed {format_tool_duration(elapsed_ms)}"))

        lines = [""]
        lines.append(self._bg_line("", width, bg_token))
        for content_line in content_lines:
            lines.append(self._bg_line(" " + content_line, width, bg_token))
        lines.append(self._bg_line("", width, bg_token))
        images: List[Tuple[int, int, int, int]] = []
        if result is not None:
            content = _get_field(result, "content")
            if isinstance(content, list):
                for block in content:
                    if _get_field(block, "type") == "image":
                        img_lines, specs = self._image_block_lines(block, width)
                        base = len(lines)
                        lines.extend(img_lines)
                        for image_id, cols, rows in specs:
                            images.append((base, image_id, cols, rows))
        return lines, images

    def _extension_tool_renderer(self, name: str, kind: str):
        """Return an extension-provided renderCall/renderResult for a tool, if any."""
        host = getattr(self, "extension_host", None)
        if host is None:
            return None
        renderers = host.get_tool_renderers(name)
        if not renderers:
            return None
        return renderers.get(kind)
    def _format_tool_call_line(self, name: str, args: dict, context: Optional[dict] = None) -> str:
        """Extension renderCall if the tool has one, otherwise the built-in format."""
        ext = self._extension_tool_renderer(name, "renderCall")
        if ext is not None:
            try:
                render_context = dict(context or {})
                # Extensions may decorate the built-in line instead of replacing it,
                # which keeps hyperlinks and arg formatting in one place.
                render_context.setdefault(
                    "builtin_call_line", lambda: self._builtin_tool_call_line(name, args, render_context)
                )
                rendered = ext(args, self.theme, render_context)
                if isinstance(rendered, str) and rendered:
                    return rendered
            except Exception:
                pass
        return self._builtin_tool_call_line(name, args, context)

    def _builtin_tool_call_line(self, name: str, args: dict, context: Optional[dict] = None) -> str:
        """Port of the per-tool renderCall formats (core/tools/renderers/*)."""
        t = self.theme
        # A tool call whose arguments are still streaming has keys that simply have not
        # arrived yet; only a finished call can have an argument that is really wrong.
        drafting = not (context or {}).get("arguments_final", True)

        def invalid(text: str) -> str:
            return t.fg("toolOutput", "...") if drafting else t.fg("error", text)

        def path_display(raw, empty_fallback: Optional[str] = None):
            if raw is None:
                return invalid("[invalid arg]")
            value = raw or empty_fallback
            if not value:
                return t.fg("toolOutput", "...")
            styled = t.fg("accent", shorten_home_path(str(value)))
            return _osc8_link(styled, str(value), self.cwd)

        def arg_str(value):
            if isinstance(value, str):
                return value
            return None if value is None else ""

        title = lambda text: t.bold(t.fg("toolTitle", text))
        if name == "bash":
            command = arg_str(args.get("command"))
            command_display = invalid("[invalid arg]") if command is None else (command or t.fg("toolOutput", "..."))
            line = title(f"$ {command_display}")
            timeout = args.get("timeout")
            if timeout:
                line += t.fg("muted", f" (timeout {timeout}s)")
            return line
        if name == "read":
            raw_path = arg_str(args.get("file_path", args.get("path")))
            line = title("read") + " " + path_display(raw_path)
            offset, limit = args.get("offset"), args.get("limit")
            if offset is not None or limit is not None:
                try:
                    start = int(offset) if offset not in (None, "") else 1
                    if limit not in (None, ""):
                        count = int(limit)
                        end = start + count - 1
                        line += t.fg("warning", f":{start}-{end}" if end else f":{start}")
                    else:
                        line += t.fg("warning", f":{start}")
                except (TypeError, ValueError):
                    pass
            return line
        if name == "grep":
            pattern = arg_str(args.get("pattern"))
            raw_path = arg_str(args.get("path"))
            path = "." if raw_path == "" else raw_path
            text = title("grep") + " "
            text += invalid("[invalid arg]") if pattern is None else t.fg("accent", f"/{pattern or ''}/")
            text += t.fg("toolOutput", f" in {'.' if path is None or path == '' else path}")
            if args.get("glob"):
                text += t.fg("toolOutput", f" ({args['glob']})")
            if args.get("limit") is not None:
                text += t.fg("toolOutput", f" limit {args['limit']}")
            return text
        if name == "find":
            pattern = arg_str(args.get("pattern"))
            raw_path = arg_str(args.get("path"))
            path = "." if raw_path in (None, "") else raw_path
            text = title("find") + " "
            text += invalid("[invalid arg]") if pattern is None else t.fg("accent", pattern or "")
            text += t.fg("toolOutput", f" in {path}")
            if args.get("limit") is not None:
                text += t.fg("toolOutput", f" (limit {args['limit']})")
            return text
        if name in ("edit", "write", "ls"):
            key = "file_path" if name != "ls" else "path"
            raw_path = arg_str(args.get(key, args.get("path")))
            empty_fallback = "." if name == "ls" else None
            text = title(name) + " " + path_display(raw_path, empty_fallback)
            if name == "ls" and args.get("limit") is not None:
                text += t.fg("toolOutput", f" (limit {args['limit']})")
            return text
        if name.startswith("mcp__"):
            # MCP tools render with their `server/tool` label (port of createMcpToolRenderers).
            parts = name.split("__", 2)
            label = f"{parts[1]}/{parts[2]}" if len(parts) == 3 else name
            header = title(label)
            if not args:
                return header
            pairs = " ".join(f"{key}={json.dumps(value)}" for key, value in args.items())
            if len(pairs) > 100:
                pairs = pairs[:97] + "..."
            return f"{header} {t.fg('muted', pairs)}"
        # Generic fallback (port of formatToolCallWithArgs, collapsed).
        header = title(name)
        if not args:
            return header
        pairs = " ".join(f"{key}={json.dumps(value)}" for key, value in args.items())
        if len(pairs) > 100:
            pairs = pairs[:97] + "..."
        return f"{header} {t.fg('muted', pairs)}"

    def _partial_result_lines(self, name: str, args: dict) -> List[str]:
        """The placeholder an extension renders while its tool is still running."""
        ext = self._extension_tool_renderer(name, "renderResult")
        if ext is None:
            return []
        try:
            return ext(_PendingResult(), self.theme, {"expanded": self.expanded, "isError": False, "args": args, "isPartial": True})
        except Exception:
            return []

    def _format_tool_result_lines(self, name: str, args: dict, result) -> List[str]:
        """Port of the per-tool renderResult formats (collapsed state)."""
        t = self.theme

        ext = self._extension_tool_renderer(name, "renderResult")
        if ext is not None:
            try:
                _ext_is_error = bool(_get_field(result, "isError"))
                return ext(
                    result,
                    self.theme,
                    {"expanded": self.expanded, "isError": _ext_is_error, "args": args},
                )
            except Exception:
                pass
        is_error = bool(_get_field(result, "isError"))
        content = _get_field(result, "content") or []
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        text = ""
        if isinstance(content, list):
            texts = [
                _get_field(b, "text") or ""
                for b in content
                if (b.get("type") if isinstance(b, dict) else getattr(b, "type", None)) == "text"
            ]
            text = "\n".join(texts)

        lines: List[str] = []
        if name == "bash":
            details = _get_field(result, "details") or {}
            if not isinstance(details, dict):
                details = {}
            truncation = details.get("truncation") or {}
            full_path = details.get("fullOutputPath")
            full_error = details.get("fullOutputError")
            output = text.strip()
            # The model already carries the footer in its copy of the output. Showing it twice
            # is noise, so the display drops it and states the same facts as a warning line.
            marker = full_path or full_error
            if truncation.get("truncated") and marker and output.endswith("]"):
                footer_start = output.rfind("\n\n[")
                if footer_start != -1 and marker in output[footer_start:]:
                    output = output[:footer_start].rstrip()
            if output:
                all_lines = output.split("\n")
                preview = all_lines if self.expanded else all_lines[-5:]
                hidden = len(all_lines) - len(preview)
                lines.append("")
                if hidden > 0:
                    lines.append(
                        t.fg("muted", f"... ({hidden} earlier lines,")
                        + " " + t.fg("dim", "ctrl+o") + t.fg("muted", " to expand") + t.fg("muted", ")")
                    )
                lines.extend(t.fg("toolOutput", line) for line in preview)
            if truncation.get("truncated") or full_path or full_error:
                warnings = []
                if full_path:
                    warnings.append(f"Full output: {full_path}")
                elif full_error:
                    warnings.append(f"Could not save the full output: {full_error}")
                if truncation.get("truncated"):
                    if truncation.get("truncatedBy") == "lines":
                        warnings.append(
                            f"Truncated: showing {truncation.get('outputLines')} of {truncation.get('totalLines')} lines"
                        )
                    else:
                        limit = truncation.get("maxBytes") or DEFAULT_MAX_BYTES
                        warnings.append(
                            f"Truncated: {truncation.get('outputLines')} lines shown ({format_size(limit)} limit)"
                        )
                lines.append("")
                lines.append(t.fg("warning", "[" + ". ".join(warnings) + "]"))
            duration_ms = _get_field(result, "durationMs", "duration_ms")
            if duration_ms is not None:
                lines.append("")
                lines.append(t.fg("muted", f"Took {format_tool_duration(duration_ms)}"))
            return lines
        if name == "read":
            # Collapsed successful reads show nothing; expanded shows the content.
            if is_error and text.strip():
                lines.append("")
                lines.append(t.fg("error", text.strip()))
            elif self.expanded and text.strip():
                lines.append("")
                for shown in text.strip().split("\n")[:50]:
                    lines.append(t.fg("toolOutput", shown))
            return lines
        if name == "write":
            if is_error and text.strip():
                lines.append("")
                lines.append(t.fg("error", text.strip()))
            return lines
        if name in ("grep", "find", "ls"):
            max_lines = 15 if name == "grep" else 20
            output = text.strip()
            if output:
                all_lines = output.split("\n")
                preview = all_lines if self.expanded else all_lines[:max_lines]
                remaining = len(all_lines) - len(preview)
                lines.append("")
                lines.extend(t.fg("toolOutput", line) for line in preview)
                if remaining > 0:
                    lines.append(
                        t.fg("muted", f"... ({remaining} more lines,")
                        + " " + t.fg("dim", "ctrl+o") + t.fg("muted", " to expand") + t.fg("muted", ")")
                    )
            return lines
        if name.startswith("mcp__"):
            # MCP results: 5-line preview, then the full-output path when truncated (port of
            # createMcpToolRenderers renderResult).
            output = text.strip()
            if output:
                all_lines = output.split("\n")
                preview = all_lines if self.expanded else all_lines[:5]
                remaining = len(all_lines) - len(preview)
                lines.extend(t.fg("toolOutput", line) for line in preview)
                if remaining > 0:
                    lines.append(
                        t.fg("muted", f"... ({remaining} more lines,")
                        + " " + t.fg("dim", "ctrl+o") + t.fg("muted", " to expand") + t.fg("muted", ")")
                    )
            details = _get_field(result, "details") or {}
            full_output_path = details.get("fullOutputPath") if isinstance(details, dict) else getattr(details, "fullOutputPath", None)
            if full_output_path:
                lines.append(t.fg("muted", f"Full output: {full_output_path}"))
            return lines
        # Generic fallback (createResultFallback): first 10 lines + hint.
        output = text
        if output:
            all_lines = output.split("\n")
            preview = all_lines[:10]
            remaining = len(all_lines) - len(preview)
            lines.extend(t.fg("toolOutput", line) for line in preview)
            if remaining > 0:
                lines.append(
                    t.fg("muted", f"... ({remaining} more lines,")
                    + " " + t.fg("dim", "ctrl+o") + t.fg("muted", " to expand") + t.fg("muted", ")")
                )
        details = _get_field(result, "details") or {}
        full_output_path = details.get("fullOutputPath") if isinstance(details, dict) else getattr(details, "fullOutputPath", None)
        if full_output_path:
            lines.append(t.fg("muted", f"Full output: {full_output_path}"))
        return lines

    def _render_custom(self, msg, width: int) -> List[str]:
        role = msg.get("role") if isinstance(msg, dict) else getattr(msg, "role", None)
        t = self.theme
        if role == "bashExecution":
            command = msg.get("command", "") if isinstance(msg, dict) else getattr(msg, "command", "")
            output = msg.get("output", "") if isinstance(msg, dict) else getattr(msg, "output", "")
            exit_code = msg.get("exitCode") if isinstance(msg, dict) else getattr(msg, "exitCode", None)
            t = self.theme
            border = t.style("─" * width, fg="bashMode")
            out = ["", border]
            out.append(" " + t.bold(t.fg("bashMode", f"$ {command}")))
            if output:
                out.append("")
                for line in output.split("\n")[-20:]:
                    out.append(" " + t.fg("muted", line))
            if exit_code not in (None, 0):
                out.append("")
                out.append(" " + t.fg("error", f"(exit {exit_code})"))
            out.append(border)
            return out
        if role in ("branchSummary", "compactionSummary"):
            summary = msg.get("summary", "") if isinstance(msg, dict) else getattr(msg, "summary", "")
            return [t.style("— " + summary[:80], fg="dim", italic=True), ""]
        return []

    def _highlight_query(self, segs: List[Tuple[str, dict]]) -> List[Tuple[str, dict]]:
        query = self._search_query
        if not query:
            return segs
        out: List[Tuple[str, dict]] = []
        lowered = query.lower()
        for text, style in segs:
            if not text:
                out.append((text, style))
                continue
            lower = text.lower()
            start = 0
            while True:
                idx = lower.find(lowered, start)
                if idx < 0:
                    out.append((text[start:], style))
                    break
                if idx > start:
                    out.append((text[start:idx], style))
                highlighted = dict(style)
                highlighted["bg"] = "selectedBg"
                out.append((text[idx : idx + len(query)], highlighted))
                start = idx + len(query)
        return out

    def _render_markdown(self, text: str, width: int, fg: Optional[str] = None, italic: bool = False) -> List[List]:
        """Markdown into styled segment lines (see tui/markdown.py)."""
        from .markdown import MarkdownRenderer

        from .latex import render_latex

        renderer = MarkdownRenderer(
            self.theme,
            _visible_width,
            highlight=self._highlight_code,
            mermaid=self._render_mermaid,
            latex=render_latex,
            default_fg=fg,
            default_italic=italic,
        )
        lines = renderer.render(text, width)
        return [self._highlight_query(line) for line in lines]

    # Token colors for pygments-highlighted code blocks.
    _PYGMENTS_COLORS = {
        "Comment": "dim",
        "Comment.Preproc": "mdHeading",
        "Keyword": "accent",
        "Keyword.Constant": "accent",
        "Keyword.Namespace": "accent",
        "Keyword.Type": "accent",
        "Name.Builtin": "accent",
        "Name.Class": "mdHeading",
        "Name.Function": "mdHeading",
        "Name.Decorator": "mdHeading",
        "Name.Exception": "error",
        "Literal": "success",
        "Literal.String": "success",
        "Literal.Number": "warning",
        "Literal.Date": "warning",
        "Operator": "muted",
        "Punctuation": "muted",
        "Error": "error",
    }

    def _image_id_for(self, raw: bytes) -> int:
        import hashlib

        digest = hashlib.sha256(raw).digest()
        if digest not in self._image_ids:
            self._image_ids[digest] = self._next_image_id
            self._next_image_id += 1
        return self._image_ids[digest]

    def _image_block_lines(self, block, width: int) -> Tuple[List[str], List[Tuple[int, int, int, int]]]:
        """Lines reserving space for one image block, plus kitty placements."""
        data = _get_field(block, "data") or ""
        mime = _get_field(block, "mime_type") or _get_field(block, "mimeType") or ""
        try:
            raw = base64.b64decode(data)
        except Exception:
            raw = b""
        w_px, h_px = _image_size(raw)
        if not _kitty_support() or not (w_px and h_px):
            label = f"[image: {mime or 'unknown'}" + (f" {w_px}x{h_px}" if w_px else "") + "]"
            return [" " + self.theme.fg("muted", label)], []
        cell_w, cell_h = self.cell_size
        cols = max(4, min(width - 2, round(w_px / cell_w)))
        rows = max(1, min(30, round(h_px / cell_h)))
        image_id = self._image_id_for(raw)
        self._image_data[image_id] = data
        self._image_px[image_id] = (w_px, h_px)
        return [""] * rows, [(image_id, cols, rows)]

    def _render_mermaid(self, source: str, width: int) -> List[List]:
        art = None if self._streaming else render_mermaid_art(source, self._mermaid_cache)
        code_lines = [[(line, {"fg": "mdCodeBlock"})] for line in source.split("\n")]
        if art is None:
            return code_lines
        warning = None
        if art.get("warnings"):
            warning = f"Mermaid diagram not rendered: {art['warnings'][0]}"
        elif art["width"] > width:
            warning = f"Mermaid diagram not rendered: needs {art['width']} columns, {width} available"
        if warning:
            return [[(warning, {"fg": "warning"})]] + code_lines
        lines = []
        for row in art["styled"]:
            segs = []
            for span in row:
                token, bold = _MERMAID_ROLE_COLORS.get(span.get("r", "none"), ("text", False))
                segs.append((span["t"], {"fg": token, "bold": bold}))
            lines.append(segs)
        return lines

    def _highlight_code(self, code: str, lang: Optional[str]) -> List[List]:
        """Syntax-highlight a code block with pygments (system library), as segment lines."""
        try:
            import pygments
            from pygments.lexers import get_lexer_by_name, guess_lexer
            from pygments.token import Token

            lexer = None
            if lang:
                try:
                    lexer = get_lexer_by_name(lang)
                except Exception:
                    lexer = None
            if lexer is None:
                lexer = guess_lexer(code)

            def color_for(ttype):
                t = ttype
                while t is not None:
                    name = str(t)
                    key = name[len("Token."):] if name.startswith("Token.") else name
                    color = self._PYGMENTS_COLORS.get(key)
                    if color:
                        return color
                    t = t.parent
                return "mdCodeBlock"

            lines: List[List] = [[]]
            for ttype, value in pygments.lex(code, lexer):
                color = color_for(ttype)
                parts = value.split("\n")
                for idx, part in enumerate(parts):
                    if idx > 0:
                        lines.append([])
                    if part:
                        lines[-1].append((part, {"fg": color}))
            # A trailing newline in the source lexes as an empty line; drop it.
            while lines and not any(segment[0] for segment in lines[-1]):
                lines.pop()
            return lines or [[]]
        except Exception:
            return [[(line, {"fg": "mdCodeBlock"})] for line in code.split("\n")]

    def _join_line(self, segments: List) -> str:
        """Render markdown segments to ANSI: styles, code spans, links and math."""
        if not segments:
            return ""
        out = []
        t = self.theme
        for text, style in segments:
            if not text:
                continue
            if style.get("code"):
                out.append(t.style(text, fg=style.get("fg") or "mdCode"))
            elif style.get("link"):
                out.append(self._markdown_link(text, style["link"]))
            elif style.get("math"):
                from .latex import render_latex

                source = style["math"]
                rendered = render_latex(source)
                out.append(t.style(rendered if rendered is not None else source, fg=style.get("fg")))
            else:
                out.append(
                    t.style(
                        text,
                        fg=style.get("fg"),
                        bg=style.get("bg"),
                        bold=style.get("bold", False),
                        dim=style.get("dim", False),
                        italic=style.get("italic", False),
                        underline=style.get("underline", False),
                        strikethrough=style.get("strikethrough", False),
                    )
                )
        return "".join(out)

    def _markdown_link(self, text: str, url: str) -> str:
        t = self.theme
        styled = t.style(text, fg="mdLink", underline=True)
        # The URL goes out verbatim; _osc8_link is for file paths and would
        # mangle http(s) URLs into file:// paths under the cwd.
        return f"\x1b]8;;{url}\x07{styled}\x1b]8;;\x07"

# Application ----------------------------------------------------------------


BUILTIN_COMMANDS = {
    "/help": "Show help",
    "/new": "Start a new session",
    "/quit": "Quit tau (also /exit, /q)",
    "/model": "Show or set the model",
    "/thinking": "Set thinking level (<level>)",
    "/name": "Set the session display name",
    "/session": "Show session info",
    "/clear": "Clear the transcript view",
    "/compact": "Compact the session context",
    "/attach": "Attach a file to the next prompt",
    "/resume": "Resume another session",
    "/tree": "Browse and jump to session branches",
    "/mcp": "Show MCP server status",
    "/trust": "Trust or distrust this project",
    "/settings": "Open the settings selector",
}

_CLIPBOARD_IMAGE_TYPES = ("image/png", "image/jpeg", "image/webp", "image/gif")
_CLIPBOARD_IMAGE_EXTS = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"}
_IMAGE_MIME_BY_EXT = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp", "gif": "image/gif"}


def _pick_clipboard_image_type(types) -> Optional[str]:
    for preferred in _CLIPBOARD_IMAGE_TYPES:
        if preferred in types:
            return preferred
    return None


def _clipboard_image() -> Optional[Tuple[bytes, str]]:
    """Read an image from the system clipboard as (bytes, file extension), or None."""
    if shutil.which("wl-paste"):
        try:
            listing = subprocess.run(["wl-paste", "--list-types"], capture_output=True, text=True, timeout=5)
            if listing.returncode == 0:
                mime = _pick_clipboard_image_type([line.strip() for line in listing.stdout.splitlines()])
                if mime:
                    data = subprocess.run(["wl-paste", "--type", mime, "--no-newline"], capture_output=True, timeout=5)
                    if data.returncode == 0 and data.stdout:
                        return data.stdout, _CLIPBOARD_IMAGE_EXTS[mime]
        except (OSError, subprocess.SubprocessError):
            pass
    if shutil.which("xclip"):
        try:
            targets = subprocess.run(
                ["xclip", "-selection", "clipboard", "-t", "TARGETS", "-o"],
                capture_output=True, text=True, timeout=5,
            )
            if targets.returncode == 0:
                mime = _pick_clipboard_image_type(targets.stdout.split())
                if mime:
                    data = subprocess.run(
                        ["xclip", "-selection", "clipboard", "-t", mime, "-o"],
                        capture_output=True, timeout=5,
                    )
                    if data.returncode == 0 and data.stdout:
                        return data.stdout, _CLIPBOARD_IMAGE_EXTS[mime]
        except (OSError, subprocess.SubprocessError):
            pass
    return None


def _attachment_blocks(paths: List[str]) -> List[dict]:
    """Turn queued attachment paths into user-content blocks. Image files become
    image blocks; any other file is included as text."""
    blocks: List[dict] = []
    for path in paths:
        ext = os.path.splitext(path)[1].lower().lstrip(".")
        mime = _IMAGE_MIME_BY_EXT.get(ext)
        with open(path, "rb") as handle:
            data = handle.read()
        if mime:
            blocks.append({"type": "image", "data": base64.b64encode(data).decode(), "mimeType": mime})
        else:
            blocks.append({"type": "text", "text": f"Contents of {path}:\n{data.decode('utf-8', 'replace')}"})
    return blocks


_LOVELY_MERMAID_CANDIDATES = (
    os.environ.get("TAU_LOVELY_MERMAID"),
    os.path.expanduser("~/devel/pi/node_modules/lovely-mermaid/dist/index.js"),
)

_MERMAID_ROLE_COLORS = {
    "border": ("borderMuted", False),
    "text": ("text", False),
    "edge": ("accent", False),
    "label": ("text", False),
    "edgeLabel": ("text", False),
    "title": ("accent", True),
    "none": ("text", False),
}


def _node_binary() -> Optional[str]:
    found = shutil.which("node")
    if found:
        return found
    return None


def render_mermaid_art(source: str, cache: dict) -> Optional[dict]:
    """Render mermaid source to Unicode art with lovely-mermaid (the renderer the
    original TUI uses), executed through node. Returns None when unavailable or
    unparsable; results are cached per source."""
    if source in cache:
        return cache[source]
    result = None
    node = _node_binary()
    entry = next((p for p in _LOVELY_MERMAID_CANDIDATES if p and os.path.exists(p)), None)
    if node and entry:
        script = (
            "import { readFileSync } from 'node:fs';"
            f"import {{ render }} from {json.dumps(entry)};"
            "const art = render(readFileSync(0, 'utf-8'));"
            "if (art) console.log(JSON.stringify({ width: art.width, warnings: art.warnings,"
            " plain: art.plain, styled: art.styled.map((r) => r.map((s) => ({ t: s.text, r: s.role }))) }));"
        )
        try:
            proc = subprocess.run(
                [node, "--input-type=module", "-e", script],
                input=source, capture_output=True, text=True, timeout=10,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                result = json.loads(proc.stdout)
        except (OSError, subprocess.SubprocessError, ValueError):
            result = None
    cache[source] = result
    return result


def format_tool_duration(ms) -> str:
    """Port of render-utils.ts formatToolDuration."""
    seconds = ms / 1000
    if seconds < 60:
        return f"{seconds:.1f}s"
    total_seconds = int(seconds)
    minutes = total_seconds // 60
    remainder = total_seconds % 60
    if minutes < 60:
        return f"{minutes}m {remainder}s"
    hours = minutes // 60
    return f"{hours}h {minutes % 60}m {remainder}s"


def format_tokens(count: int) -> str:
    if count < 1000:
        return str(count)
    if count < 10000:
        return f"{count / 1000:.1f}k"
    if count < 1000000:
        return f"{round(count / 1000)}k"
    if count < 10000000:
        return f"{count / 1000000:.1f}M"
    return f"{round(count / 1000000)}M"


class InteractiveApp:
    def __init__(self, session, theme_name: str = "dark", show_thinking: bool = True):
        self.session = session
        self.theme = load_theme(theme_name)
        self.show_thinking = show_thinking
        self.terminal = Terminal()
        self.editor = Editor()
        self.parser = KeyParser()
        self.renderer = TranscriptRenderer(self.theme, show_thinking)
        self.renderer.extension_host = getattr(self.session, "extension_host", None)
        # Live edit previews and in-flight tool calls, shared with the transcript renderer.
        self.previews: dict = {}
        self._running_calls: set = set()
        self._tool_started_at: dict = {}
        self._preview_lock = threading.Lock()
        self._preview_gen = 0  # invalidation counter; node's previewGeneration
        self.renderer.previews = self.previews
        self.renderer.running_calls = self._running_calls
        self.renderer.call_started_at = self._tool_started_at
        self.transcript: List[str] = []  # rendered transcript lines (ANSI)
        # Absolute transcript line where the viewport starts; None = pinned to the bottom.
        self._view_start: Optional[int] = None
        self._last_start = 0
        self._last_th = 0
        self.running = False
        self.should_exit = False
        self.status_text: Optional[str] = None
        self.streaming_message = None

        self._dirty = threading.Event()
        # Self-pipe: wakes the render loop's select the moment an event marks dirty.
        self._wake_r, self._wake_w = os.pipe()
        os.set_blocking(self._wake_r, False)
        os.set_blocking(self._wake_w, False)
        self._slash_menu: Optional[List[Tuple[str, str]]] = None
        self.tools_expanded = False
        self.overlay: Optional[dict] = None
        self._slash_lock = False
        self._transmitted: set = set()
        self._pending_attachments: List[str] = []
        self._search: Optional[str] = None
        self._search_pos = 0
        self._overlay_filter = ""
        self._compacting = False
        self._mouse_sel: Optional[dict] = None
        self._mouse_button: Optional[int] = None
        # OSC 8 link armed by a mouse press; a release without dragging opens it.
        self._pressed_url: Optional[str] = None
        # Last rendered frame rows, for hit-testing OSC 8 links on mouse clicks.
        self._last_frame: List[str] = []
        self._tree_filter = "default"
        self._slash_kind: Optional[str] = None
        self._slash_selected = 0
        self._lock = threading.Lock()
        self._worker: Optional[threading.Thread] = None
        self._running_flag = False
        # Ordered set of running tool names (dict = insertion-ordered set) for the status line.
        self._active_tools: dict = {}
        self._last_transcript_refresh = 0.0
        self._transcript_stale = False
        # First display row of the input box, once its content outgrows the box.
        self._editor_scroll = 0

        self._git_branch: Optional[str] = None
        self._git_branch_checked = False
        self.session.subscribe(self._on_session_event)
        self._startup_lines = self._build_startup_lines()

    # -- session events (called from the worker thread)

    def _mark_dirty(self):
        self._dirty.set()
        try:
            os.write(self._wake_w, b"\x01")
        except OSError:
            pass


    def set_status(self, message: Optional[str] = None):
        """Set the footer status line; extensions reach this via ctx.ui.notify."""
        self.status_text = message
        self._mark_dirty()
    def _on_session_event(self, event: dict):
        # Runs on the worker thread; a rendering bug here must never stall the agent loop.
        try:
            self._handle_session_event(event)
        except Exception:
            import traceback

            traceback.print_exc(file=sys.stderr)
        finally:
            self._mark_dirty()

    def _handle_session_event(self, event: dict):
        etype = event.get("type")
        if etype == "message_update":
            self.streaming_message = event.get("message")
            # Full transcript re-renders are expensive; coalesce bursts of streaming
            # deltas and let the render loop (which redraws while running) pick up
            # the latest state instead of blocking the worker thread on every chunk.
            now = time.monotonic()
            if now - self._last_transcript_refresh < 0.05:
                self._transcript_stale = True
            else:
                self._refresh_transcript()
        elif etype == "message_end":
            message = event.get("message")
            role = message.get("role") if isinstance(message, dict) else getattr(message, "role", None)
            if role == "assistant":
                self.streaming_message = None
            self._refresh_transcript()
        elif etype == "tool_execution_start":
            name = event.get("toolName")
            if name:
                self._active_tools[name] = True
            call_id = event.get("toolCallId")
            if call_id:
                with self._preview_lock:
                    self._running_calls.add(call_id)
                self._tool_started_at[call_id] = time.monotonic()
                self._cancel_preview(call_id)
            # Render the block now: while the tool runs it shows the extension's partial
            # state ("Editing..."), and a fast tool would otherwise skip that frame.
            self._refresh_transcript()
        elif etype == "tool_execution_end":
            name = event.get("toolName")
            if name in self._active_tools:
                del self._active_tools[name]
            call_id = event.get("toolCallId")
            if call_id:
                with self._preview_lock:
                    self._running_calls.discard(call_id)
                self._tool_started_at.pop(call_id, None)
                self._cancel_preview(call_id)
                with self._preview_lock:
                    self.previews.pop(call_id, None)
        elif etype in ("agent_end", "turn_end"):
            self.streaming_message = None
            self._refresh_transcript()
            if etype == "agent_end":
                self._maybe_auto_compact()
                self._active_tools.clear()
    def _refresh_transcript(self):
        self._last_transcript_refresh = time.monotonic()
        self._transcript_stale = False
        messages = list(self.session.messages)
        with self._lock:
            streaming = self.streaming_message
        if streaming is not None:
            # The partial assistant message lives only in the loop's context snapshot
            # until message_end, so append it here to show live streaming.
            messages.append(streaming)
        self._schedule_tool_previews(messages)
        width = max(20, self.terminal.cols)
        rendered = self.renderer.render_messages(messages, width, self.running)
        with self._lock:
            self.transcript = rendered
    # -- live edit previews

    PREVIEW_DEBOUNCE = 0.12

    def _schedule_tool_previews(self, messages: list):
        """Run each pending edit tool's preview off the render thread.

        Mirrors the reference's makeRenderCall: preview while the arguments settle, drop
        the preview once the tool starts or its result lands.
        """
        host = getattr(self.session, "extension_host", None)
        if host is None:
            return
        results = self.renderer._results_by_id
        for message in messages:
            role = _get_field(message, "role")
            if role != "assistant":
                continue
            content = _get_field(message, "content") or []
            if not isinstance(content, list):
                continue
            for block in content:
                if _get_field(block, "type") != "toolCall":
                    continue
                call_id = _get_field(block, "id")
                name = _get_field(block, "name")
                if not call_id or not name:
                    continue
                renderers = host.get_tool_renderers(name) or {}
                preview_fn = renderers.get("preview")
                if preview_fn is None or call_id in results or call_id in self._running_calls:
                    continue
                args = _get_field(block, "arguments") or {}
                if not isinstance(args, dict) or not args:
                    continue
                key = json.dumps(args, sort_keys=True, default=str)
                with self._preview_lock:
                    entry = self.previews.get(call_id)
                    if entry is not None and entry.get("key") == key:
                        continue  # these exact arguments are already previewed
                    if entry is not None and entry.get("cancel") is not None:
                        entry["cancel"].set()
                    cancel = threading.Event()
                    self._preview_gen += 1
                    generation = self._preview_gen
                    self.previews[call_id] = {
                        "key": key,
                        "state": "pending",
                        "preview": None,
                        "cancel": cancel,
                        "generation": generation,
                    }
                threading.Thread(
                    target=self._run_preview,
                    args=(call_id, name, key, args, preview_fn, cancel, generation),
                    daemon=True,
                ).start()

    def _run_preview(self, call_id, name, key, args, preview_fn, cancel, generation):
        """Off-thread preview worker; `cancel` doubles as the debounce delay."""
        signal = _PreviewSignal(cancel)
        cancel.wait(self.PREVIEW_DEBOUNCE)
        if cancel.is_set() or signal.aborted:
            return
        host = self.session.extension_host
        cwd = getattr(host, "cwd", None) or os.getcwd()
        try:
            result = preview_fn(args, cwd, signal)
        except Exception:
            result = None
            result = None
        if cancel.is_set() or signal.aborted:
            return
        with self._preview_lock:
            entry = self.previews.get(call_id)
            if entry is None or entry.get("key") != key or entry.get("generation") != generation:
                return
            entry["preview"] = result if isinstance(result, dict) else None
            entry["state"] = "done"
        self._mark_dirty()

    def _cancel_preview(self, call_id):
        with self._preview_lock:
            entry = self.previews.get(call_id)
            if entry is None:
                return
            self._preview_gen += 1
            entry["generation"] = self._preview_gen
            cancel = entry.get("cancel")
            if cancel is not None:
                cancel.set()

    # -- startup header & loaded resources
    def _build_startup_lines(self) -> List[str]:
        """Port of the startup header + loaded-resources block (interactive-mode.ts).

        quietStartup decides how much shows: true hides the header and the details,
        "header" keeps the header and drops the details, false shows everything.
        """
        t = self.theme
        quiet = self.session.settings_manager.get("quietStartup")
        show_header = quiet is not True
        show_details = quiet is False
        if not show_header and not show_details:
            return []

        from .. import __version__

        def hint(keys: str, description: str) -> str:
            return t.style(keys, fg="dim") + t.style(f" {description}", fg="muted")

        lines: List[str] = []
        if show_header:
            sep = t.style(" · ", fg="muted")
            hints = sep.join([
                hint("escape", "interrupt"),
                hint("ctrl+c", "copy"),
                hint("ctrl+d", "exit"),
                hint("/", "commands"),
                hint("!", "bash"),
                hint("ctrl+o", "more"),
            ])
            top, bottom = tau_logo_lines()
            lines.extend([
                "",
                f" {top} {t.style('v' + __version__, fg='dim')}",
                f" {bottom} {hints}",
                " " + t.style("Press ctrl+o to show full startup help and loaded resources.", fg="dim"),
                "",
            ])
            if not getattr(self.session, "no_role_prompt", False):
                lines.extend([
                    " " + t.style("Tau can explain its own features and look up its docs. Ask it how to use or extend Tau.", fg="dim"),
                    "",
                ])
        if not show_details:
            return lines

        # [Context]: context files plus APPEND_SYSTEM.md sources.
        context_paths = [cf["path"] for cf in self.session._context_files]
        append_paths = () if self.session.no_context_files else (
            os.path.join(self.session.cwd, ".tau", "APPEND_SYSTEM.md"),
            os.path.join(self.session.agent_dir, "APPEND_SYSTEM.md"),
        )
        for path in append_paths:
            if os.path.isfile(path):
                context_paths.append(path)
        if context_paths:
            lines.append("")
            lines.append(t.style("[Context]", fg="mdHeading"))
            for path in context_paths:
                lines.append(t.style("  " + self._format_context_path(path), fg="dim"))
            lines.append("")

        # [Skills]: discovered skill names.
        skill_names = sorted(skill.name for skill in self.session.skills)
        if skill_names:
            lines.append(t.style("[Skills]", fg="mdHeading"))
            lines.append(t.style("  " + ", ".join(skill_names), fg="dim"))
            lines.append("")

        # [Extensions]: display-only; TS extensions cannot run in the port, but their
        # basenames are listed for visual parity.
        packages = self.session.settings_manager.get("packages") or []
        ext_labels = sorted(os.path.basename(str(package)) for package in packages)
        if ext_labels and getattr(self.session, "load_extensions", True):
            lines.append(t.style("[Extensions]", fg="mdHeading"))
            lines.append(t.style("  " + ", ".join(ext_labels), fg="dim"))
            lines.append("")

        return lines

    def _format_context_path(self, path: str) -> str:
        """Port of interactive-mode formatContextPath: cwd-relative, else home-shortened.

        Textual (no symlink resolution), matching the original's path.resolve.
        """
        cwd = os.path.abspath(self.session.cwd)
        abs_path = os.path.abspath(path if os.path.isabs(path) else os.path.join(cwd, path))
        try:
            relative = os.path.relpath(abs_path, cwd)
            if relative != ".." and not relative.startswith(".." + os.sep):
                return relative
        except ValueError:
            pass
        return shorten_home_path(path)

    def _get_git_branch(self) -> Optional[str]:
        if not self._git_branch_checked:
            self._git_branch_checked = True
            try:
                result = subprocess.run(
                    ["git", "-C", self.session.cwd, "branch", "--show-current"],
                    capture_output=True, text=True, timeout=2,
                )
                branch = result.stdout.strip()
                self._git_branch = branch or None
            except (OSError, subprocess.SubprocessError):
                self._git_branch = None
        return self._git_branch

    # -- footer

    def _usage_totals(self) -> dict:
        totals = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "cost": 0.0}
        latest_hit_rate = None
        for msg in self.session.messages:
            role = msg.get("role") if isinstance(msg, dict) else getattr(msg, "role", None)
            if role != "assistant":
                continue
            usage = msg.get("usage") if isinstance(msg, dict) else getattr(msg, "usage", None)
            if not usage:
                continue

            def _get(u, key, default=0):
                # Usage arrives as a dict (camelCase keys) or a dataclass (snake_case fields).
                if isinstance(u, dict):
                    value = u.get(key, None)
                else:
                    value = getattr(u, key, None)
                    if value is None:
                        snake = re.sub(r"(?<!^)(?=[A-Z])", "_", key).lower()
                        value = getattr(u, snake, None)
                return default if value is None else value
            totals["input"] += _get(usage, "input")
            totals["output"] += _get(usage, "output")
            totals["cache_read"] += _get(usage, "cacheRead")
            totals["cache_write"] += _get(usage, "cacheWrite")
            cost = _get(usage, "cost")
            if isinstance(cost, dict):
                totals["cost"] += cost.get("total", 0) or 0
            elif isinstance(cost, (int, float)):
                totals["cost"] += cost
            else:
                totals["cost"] += getattr(cost, "total", 0) or 0
            prompt_tokens = _get(usage, "input") + _get(usage, "cacheRead") + _get(usage, "cacheWrite")
            if prompt_tokens > 0:
                latest_hit_rate = _get(usage, "cacheRead") / prompt_tokens * 100
        totals["latest_hit_rate"] = latest_hit_rate
        return totals

    def _footer_lines(self, width: int) -> List[str]:
        """Port of footer.ts: cwd line, then usage stats left / model+thinking right."""
        t = self.theme
        session = self.session

        # Line 1: cwd (+ git branch, + session name), dim.
        pwd = format_cwd_for_footer(session.session_manager.get_cwd())
        branch = self._get_git_branch()
        if branch:
            pwd = f"{pwd} ({branch})"
        session_name = session.session_manager.get_session_name()
        if session_name:
            pwd = f"{pwd} • {session_name}"
        lines = [t.style(pwd, fg="dim")]

        # Line 2: token stats + context usage on the left, model + thinking on the right.
        parts = []
        totals = self._usage_totals()
        if totals["input"]:
            parts.append(f"↑{format_tokens(totals['input'])}")
        if totals["output"]:
            parts.append(f"↓{format_tokens(totals['output'])}")
        if totals["cache_read"]:
            parts.append(f"R{format_tokens(totals['cache_read'])}")
        if totals["cache_write"]:
            parts.append(f"W{format_tokens(totals['cache_write'])}")
        if (totals["cache_read"] or totals["cache_write"]) and totals["latest_hit_rate"] is not None:
            parts.append(f"CH{totals['latest_hit_rate']:.1f}%")
        if totals["cost"]:
            parts.append(f"${totals['cost']:.3f}")

        model = session.agent.model
        context_window = 0
        if model is not None:
            context_window = (
                getattr(model, "context_window", None)
                or (model.get("contextWindow") if isinstance(model, dict) else None)
                or 0
            )
        percent = None
        if context_window > 0:
            from ..ai.estimate import estimate_context_tokens

            estimate = estimate_context_tokens(list(session.messages))
            percent = estimate["tokens"] / context_window * 100
        auto_indicator = " (auto)" if session.settings_manager.compaction_enabled() else ""
        if percent is None:
            context_str = f"?/{format_tokens(context_window)}{auto_indicator}"
        else:
            context_str = f"{percent:.1f}%/{format_tokens(context_window)}{auto_indicator}"
        if percent is not None and percent > 90:
            context_str = t.style(context_str, fg="error")
        elif percent is not None and percent > 70:
            context_str = t.style(context_str, fg="warning")
        parts.append(context_str)
        stats_left = " ".join(parts)

        # Right side: model name + thinking level, provider in parens when there are several.
        if model is None:
            right = "no-model"
        else:
            model_id = (
                getattr(model, "id", None)
                or (model.get("id") if isinstance(model, dict) else None)
                or "no-model"
            )
            reasoning = getattr(model, "reasoning", False) or (
                model.get("reasoning") if isinstance(model, dict) else False
            )
            if reasoning:
                thinking_level = session.get_thinking_level() or "off"
                right = (
                    f"{model_id} • thinking off"
                    if thinking_level == "off"
                    else f"{model_id} • {thinking_level}"
                )
            else:
                right = model_id
            provider = getattr(model, "provider", None) or (
                model.get("provider") if isinstance(model, dict) else None
            )
            if provider and len(session.model_runtime.get_provider_ids()) > 1:
                right = f"({provider}) {right}"

        # Layout: left-aligned stats, right-aligned model, min 2 spaces between.
        left_width = _visible_width(stats_left)
        if left_width > width:
            stats_left = _truncate_to_width(stats_left, width)
            left_width = _visible_width(stats_left)
        min_padding = 2
        right_width = _visible_width(right)
        if left_width + min_padding + right_width <= width:
            padding = " " * (width - left_width - right_width)
            stats_line = t.style(stats_left, fg="dim") + t.style(padding + right, fg="dim")
        else:
            available = width - left_width - min_padding
            if available > 0:
                truncated_right = _truncate_to_width(right, available)
                padding = " " * max(0, width - left_width - _visible_width(truncated_right))
                stats_line = t.style(stats_left, fg="dim") + t.style(padding + truncated_right, fg="dim")
            else:
                stats_line = t.style(stats_left, fg="dim")
        lines.append(stats_line)
        if self._pending_attachments:
            names = ", ".join(os.path.basename(p) for p in self._pending_attachments)
            lines.append(t.style(" attached: " + _truncate_to_width(names, width - 11), fg="muted"))
        if self.status_text:
            # Status gets its own footer line; appended to the full-width stats line
            # it would wrap off-screen.
            lines.append(t.style(" " + _truncate_to_width(self.status_text, width - 1), fg="warning"))
        return lines
    # -- render

    def _view_start_index(self, total: int, height: int) -> int:
        if self._view_start is None:
            return max(0, total - height)
        return min(self._view_start, max(0, total - height))

    def _scroll_by(self, delta: int):
        height = self._last_th or 1
        total = len(self._startup_lines) + len(self.transcript)
        start = max(0, self._view_start_index(total, height) + delta)
        self._view_start = None if start >= total - height else start

    def _render(self):
        # The live shell timer counts up in whole seconds; repaint once a second while
        # any tool call is running, the way the reference's timer interval does.
        if self.renderer.running_calls and time.monotonic() - self._last_transcript_refresh >= 1.0:
            self._transcript_stale = True
        if self._transcript_stale:
            self._refresh_transcript()
        self.terminal._update_size()
        rows, cols = self.terminal.rows, self.terminal.cols
        footer = self._footer_lines(cols)
        pending_lines = self._pending_lines(cols)
        menu_lines = self._render_slash_menu(cols)
        overlay_lines = self._render_overlay(cols)
        # A selector takes the screen over: the reference swaps the editor out for it, so
        # the editor box is not drawn while any overlay is open.
        if self.overlay is not None:
            editor_lines, caret_row, caret_col = [], 0, 0
        else:
            editor_lines, caret_row, caret_col = self._render_editor(cols)
        footer_height = len(footer)
        editor_height = len(editor_lines) + len(menu_lines) + len(overlay_lines) + len(pending_lines)
        transcript_height = max(1, rows - editor_height - footer_height)

        frame: List[str] = []
        # Transcript viewport (scroll_offset lines from the bottom).
        visible_transcript = self._startup_lines + self.transcript
        total = len(visible_transcript)
        start = self._view_start_index(total, transcript_height)
        viewport = visible_transcript[start:start + transcript_height]
        # Scrolled to the very bottom again: go back to pinning.
        if self._view_start is not None and start >= total - transcript_height:
            self._view_start = None
        self._last_start = start
        self._last_th = transcript_height
        pad = transcript_height - len(viewport)
        if pad > 0:
            viewport = viewport + [""] * pad
        frame.extend(viewport[:transcript_height])
        frame.extend(pending_lines)
        frame.extend(overlay_lines)
        frame.extend(menu_lines)
        frame.extend(editor_lines)
        frame.extend(footer)
        # Kept for mouse hit-testing: row i of the frame is screen row i.
        self._last_frame = frame

        # Synchronized output: the terminal buffers everything up to ?2026l and paints
        # once, so the placement delete + redraw + re-place below never show as a flash.
        out = [f"{CSI}?2026h", f"{CSI}H"]
        placements_at_row: dict = {}
        if _kitty_support():
            if self.renderer._placements:
                # Drop placements from the previous frame; they are re-placed below. Only
                # worth sending when there are any, since it is otherwise invisible noise.
                # Delete placements only (d=a): d=A would free the transmitted image
                # data, and every redraw frame would re-place a dead image id.
                out.append("\x1b_Ga=d,d=a,q=2\x1b\\")
            placements_at_row = _viewport_image_placements(
                self.renderer._placements, start, len(self._startup_lines), transcript_height
            )
        last = len(frame) - 1
        for i, line in enumerate(frame):
            if i < transcript_height:
                for image_id, pcols, prows, hidden_top, visible_rows in placements_at_row.get(i, ()):
                    if image_id not in self._transmitted:
                        self._transmitted.add(image_id)
                        out.append(
                            _kitty_transmit(image_id, self.renderer._image_data[image_id], pcols, prows)
                        )
                    px_h = self.renderer._image_px.get(image_id, (0, 0))[1]
                    out.append(_kitty_place(image_id, pcols, prows, hidden_top, visible_rows, px_h))
            if self._mouse_sel and i < transcript_height:
                abs_line = self._last_start + i
                (s_line, s_col), (e_line, e_col) = self._mouse_sel["start"], self._mouse_sel["end"]
                if (s_line, s_col) > (e_line, e_col):
                    s_line, s_col, e_line, e_col = e_line, e_col, s_line, s_col
                if s_line <= abs_line <= e_line:
                    c0 = s_col if abs_line == s_line else 0
                    c1 = e_col if abs_line == e_line else cols
                    line = self._apply_selection_highlight(line, c0, c1)
            out.append(_truncate_to_width(line, cols))
            out.append(f"{CSI}K")  # clear to end of this line
            if i != last:
                out.append("\r\n")  # return to col 0 and move down
        # Cursor now sits at the end of the last drawn line; clear anything
        # stale below the frame (a previous, taller render) without erasing this one.
        out.append(f"{CSI}J")
        # Place the cursor in the editor.
        # +1 for the box's top border: caret_row counts lines inside the box.
        cursor_row = transcript_height + len(pending_lines) + len(menu_lines) + caret_row + 1
        cursor_col = caret_col
        out.append(f"{CSI}{cursor_row + 1};{cursor_col + 1}H")
        out.append(f"{CSI}?2026l")
        self.terminal.set_cursor_visible(self.session.settings_manager.show_hardware_cursor())
        self.terminal.write("".join(out))

    def _thinking_border_token(self) -> str:
        # The editor border follows the model's thinking level (getThinkingBorderColor).
        level = self.session.get_thinking_level() or "off"
        return {
            "off": "thinkingOff",
            "minimal": "thinkingMinimal",
            "low": "thinkingLow",
            "medium": "thinkingMedium",
            "high": "thinkingHigh",
            "xhigh": "thinkingXhigh",
            "max": "thinkingMax",
        }.get(level, "thinkingOff")

    def _editor_padding_x(self, width: int) -> int:
        """Horizontal padding for the box's content, clamped so both sides fit."""
        wanted = self.session.settings_manager.get_editor_padding_x()
        return max(0, min(wanted, (width - 1) // 2))

    def _render_editor(self, width: int) -> Tuple[List[str], int, int]:
        """The editor box, plus the caret's position among the box's own lines.

        Long lines wrap, so the caret's row is not the editor's row; content taller than
        the box scrolls, so the caret's row is not a row of the box either. The return
        value carries where the caret landed among the rows that are actually drawn.
        """
        # The original editor is a bordered box with no prompt character; the border color
        # tracks the thinking level, and while the agent runs the top border embeds the
        # working status with its spinner (Loader frames at ~80ms).
        t = self.theme
        border_token = self._thinking_border_token()
        plain_border = t.style("─" * width, fg=border_token)
        status_top = None
        if (self._running_flag or self._compacting) and width > 10:
            label = self._working_status_text()
            frame = SPINNER_FRAMES[int(time.time() / 0.08) % len(SPINNER_FRAMES)]
            text = f"{frame} {label}"
            pad = max(0, width - _visible_width(text) - 4)
            status_top = (t.style("── ", fg=border_token) + t.style(text, fg=border_token)
                          + t.style(" " + "─" * pad, fg=border_token))

        ed = self.editor
        sel = ed._sel_bounds() if ed.has_selection() else None
        padding = self._editor_padding_x(width)
        content_width = max(1, width - padding * 2)
        # Without padding the caret needs a column of its own at the right edge; with
        # padding it may overflow into it.
        layout_width = max(1, content_width - (0 if padding else 1))
        # Up/down follow the wrapped rows, so the editor needs the frame's column count.
        ed.wrap_width = layout_width
        indent = " " * padding
        draw_fake_cursor = not self.session.settings_manager.show_hardware_cursor()

        lines: List[str] = []
        caret_row, caret_col = 0, ed.col
        for i, line in enumerate(ed.lines):
            spans = _split_wrappable_spans(line, _visible_width, layout_width)
            row_base = len(lines)
            for start, (text, span_start) in enumerate(spans):
                end = span_start + len(text)
                if sel and sel[0][0] <= i <= sel[1][0]:
                    c0 = sel[0][1] if i == sel[0][0] else 0
                    c1 = sel[1][1] if i == sel[1][0] else len(line)
                    low, high = max(c0, span_start), min(c1, end)
                    if high > low:
                        text = (text[: low - span_start] + t.bg("selectedBg", text[low - span_start : high - span_start])
                                + text[high - span_start :])
                if i == ed.row and start == _caret_span(spans, ed.col):
                    # Fake cursor: reverse-video the character under the caret (the original
                    # resolves its cursor marker to reverse video; an empty cell reads as a
                    # white block).
                    if draw_fake_cursor:
                        text = _cursor_styled(text, ed.col - span_start)
                    caret_row, caret_col = row_base + start, padding + ed.col - span_start
                lines.append(indent + text)

        max_visible = max(5, self.terminal.rows * 3 // 10)
        if caret_row < self._editor_scroll:
            self._editor_scroll = caret_row
        elif caret_row >= self._editor_scroll + max_visible:
            self._editor_scroll = caret_row - max_visible + 1
        self._editor_scroll = max(0, min(self._editor_scroll, max(0, len(lines) - max_visible)))
        visible = lines[self._editor_scroll : self._editor_scroll + max_visible]
        hidden_below = len(lines) - (self._editor_scroll + len(visible))

        top = plain_border if status_top is None else status_top
        if self._editor_scroll > 0:
            top = t.style(_scroll_border("↑", self._editor_scroll, width), fg=border_token)
        bottom = (_scroll_border("↓", hidden_below, width) if hidden_below else "─" * width)
        return [top, *visible, t.style(bottom, fg=border_token)], caret_row - self._editor_scroll, caret_col

    def _working_status_text(self) -> str:
        # What the spinner is waiting for right now: a tool run, the request upload,
        # or the response stream. Falls back to a generic label between phases.
        if self._compacting:
            return "compacting"
        if self._active_tools:
            names = list(self._active_tools)
            if len(names) == 1:
                return names[0]
            return f"{names[0]} +{len(names) - 1}"
        progress = getattr(self.session, "progress", None)
        snap = progress.snapshot() if progress is not None else {}
        phase = snap.get("phase")
        if phase == "requesting":
            return "connecting"
        if phase == "sending":
            sent = snap.get("bytesSent", 0)
            if sent:
                rate = snap.get("uploadRate", 0.0)
                return f"↑ {format_bytes(sent)} @ {format_bytes(int(rate))}/s"
            return "uploading"
        if phase == "receiving":
            tokens = snap.get("tokens", 0)
            if tokens:
                rate = snap.get("tokenRate", 0.0)
                return f"↓ {format_tokens(tokens)} tok @ {rate:.0f} tok/s"
            return "waiting for first token"
        return "working"
    # -- input handling

    def _paste_clipboard(self):
        for cmd in (["xclip", "-selection", "clipboard", "-o"], ["wl-paste"], ["pbpaste"]):
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
            except (OSError, subprocess.SubprocessError):
                continue
            if proc.returncode == 0 and proc.stdout:
                self.editor.paste(proc.stdout)
                return
        # Image clipboard: write it to a temp file and insert the path, like the original.
        image = _clipboard_image()
        if image:
            data, ext = image
            path = os.path.join(tempfile.gettempdir(), f"tau-clipboard-{uuid.uuid4().hex}.{ext}")
            try:
                with open(path, "wb") as handle:
                    handle.write(data)
            except OSError as error:
                self.status_text = f"could not write clipboard image: {error}"
                return
            self.editor.paste(path)
            self.status_text = f"pasted image to {path}"
            return
        self.editor.paste()

    def _apply_selection_highlight(self, line: str, c0: int, c1: int) -> str:
        # Mouse selection gets its own, lighter blue than the theme's selectedBg
        # (which the original never paints, relying on the terminal's own selection).
        rgb = self.theme.colors.get("selectionBg")
        if rgb is None:
            from .okhsl import parse_color

            rgb = parse_color("okhsl(233 41% 45%)")
        if rgb is None:
            return line
        prefix = f"\x1b[48;2;{rgb[0]};{rgb[1]};{rgb[2]}m"
        out = []
        visible = 0
        i = 0
        in_sel = False
        while i < len(line):
            if line[i] == "\x1b":
                m = _ESCAPE_RE.match(line, i)
                if m:
                    out.append(m.group(0))
                    i = m.end()
                    continue
            now = c0 <= visible < c1
            if now != in_sel:
                out.append(prefix if now else "\x1b[49m")
                in_sel = now
            out.append(line[i])
            visible += 1
            i += 1
        if in_sel:
            out.append("\x1b[49m")
        return "".join(out)

    def _copy_selection(self):
        sel = self._mouse_sel
        if sel is None:
            return
        (s_line, s_col), (e_line, e_col) = sel["start"], sel["end"]
        if (s_line, s_col) > (e_line, e_col):
            s_line, s_col, e_line, e_col = e_line, e_col, s_line, s_col
        visible = self._startup_lines + self.transcript
        parts = []
        for line_idx in range(s_line, min(e_line, len(visible) - 1) + 1):
            text = _strip_ansi(visible[line_idx])
            if line_idx == s_line:
                text = text[s_col:]
            if line_idx == e_line:
                text = text[:e_col]
            parts.append(text)
        # Copy exactly what is selected, indentation and trailing blank lines included.
        text = "\n".join(parts)
        if not text:
            return
        self._copy_to_clipboard(text)

    def _copy_clipboard(self):
        # app.message.copy: copy the selection if there is one, else the last assistant message.
        text = self.editor.selected_text() if self.editor.has_selection() else None
        if not text:
            for msg in reversed(self.session.messages):
                role = msg.get("role") if isinstance(msg, dict) else getattr(msg, "role", None)
                if role != "assistant":
                    continue
                content = msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", [])
                texts = []
                for block in content or []:
                    btype = block.get("type") if isinstance(block, dict) else getattr(block, "type", None)
                    if btype == "text":
                        texts.append(block.get("text", "") if isinstance(block, dict) else getattr(block, "text", ""))
                text = "\n".join(texts).strip()
                break
        if not text:
            return
        self._copy_to_clipboard(text)

    def _copy_to_clipboard(self, text: str):
        for cmd in (["xclip", "-selection", "clipboard"], ["wl-copy"], ["pbcopy"]):
            try:
                # Fire and forget: xclip forks a child that owns the selection and
                # keeps the inherited stdout/stderr pipes open, so waiting for EOF
                # (capture_output) would block this thread until the timeout.
                proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
                proc.stdin.write(text.encode())
                proc.stdin.close()
                self.status_text = "copied"
                return
            except OSError:
                continue

    def _run_bash(self, command: str, exclude: bool):
        import subprocess as _sp

        self._running_flag = True
        self.running = True
        self._mark_dirty()
        try:
            proc = _sp.run(["bash", "-c", command], capture_output=True, text=True)
            output = proc.stdout + proc.stderr
            message = {
                "role": "bashExecution",
                "command": command,
                "output": output,
                "exitCode": proc.returncode,
                "cancelled": False,
                "truncated": False,
                "excludeFromContext": exclude,
                "timestamp": _now(),
            }
            self.session.session_manager.append_message(message)
            if not exclude:
                self.session.agent.messages.append(message)
        except Exception as error:
            self.status_text = str(error)
        finally:
            self._running_flag = False
            self.running = False
            self.streaming_message = None
            self._refresh_transcript()
            self._mark_dirty()

    def _run_worker(self, text: str, images=None):
        self._running_flag = True
        self.running = True
        self._mark_dirty()
        try:
            self.session.prompt(text, images)
        except Exception as error:
            self.status_text = str(error)
        finally:
            self._running_flag = False
            self.running = False
            self.streaming_message = None
            self._refresh_transcript()
            self._mark_dirty()

    def _submit(self):
        self._slash_menu = None
        text = self.editor.text().strip()
        if not text and not self._pending_attachments:
            return
        self.editor.clear()
        if text.startswith("!"):
            # Bash mode: run the command directly; `!!` excludes it from context.
            self.status_text = None
            exclude = text.startswith("!!")
            command = text[2:] if exclude else text[1:]
            self._refresh_transcript()
            self._worker = threading.Thread(target=self._run_bash, args=(command, exclude), daemon=True)
            self._worker.start()
            return
        self._mouse_sel = None
        if self._handle_command(text):
            return
        images, ok = self._take_attachments()
        if not ok:
            self.editor.set_text(text)
            self._mark_dirty()
            return
        images = images or None
        if self._running_flag:
            # Queue as a follow-up / steering message.
            content = [{"type": "text", "text": text}] + (images or [])
            self.session.steer({"role": "user", "content": content, "timestamp": _now()})
            self.status_text = "queued"
            self.editor.clear()
            self._mark_dirty()
            return
        self.editor.clear()
        self._view_start = None
        self.status_text = None
        self._refresh_transcript()
        self._worker = threading.Thread(target=self._run_worker, args=(text, images), daemon=True)
        self._worker.start()

    def _handle_key(self, key: str, info: dict):
        if self.overlay is not None:
            self._overlay_key(key, info)
            self._mark_dirty()
            return
        if self._search is not None:
            self._search_key(key, info)
            self._mark_dirty()
            return
        if key in ("char", "backspace", "delete", "newline", "alt+enter", "shift+enter"):
            self._slash_lock = False
        if key == "char":
            self.editor.insert(info["char"])
        elif key == "tab":
            if self._slash_menu:
                self._accept_slash()
            else:
                # No command menu: TAB asks for a path instead of completing one.
                self._complete_path()
        elif key == "enter":
            if self._slash_menu:
                kind = self._slash_kind
                self._accept_slash()
                if kind == "command":
                    # Complete-and-run in one keystroke; path completions only fill in.
                    self._submit()
            else:
                self._submit()
        elif key in ("newline", "shift+enter"):
            self.editor.insert_newline()
        elif key == "alt+enter":
            # app.message.followUp: queue a follow-up for after the current run.
            self._queue_followup()
        elif key == "backspace":
            self.editor.backspace()
        elif key == "delete":
            self.editor.delete_forward()
        elif key in ("left", "right"):
            mod = info.get("modifiers", 0)
            if mod in (4, 6):
                if key == "left":
                    self.editor.word_left(mod in (1, 5))
                else:
                    self.editor.word_right(mod in (1, 5))
            elif mod == 3:
                if key == "left":
                    self.editor.line_start(True)
                else:
                    self.editor.line_end(True)
            elif mod == 1:
                if key == "left":
                    self.editor.move_left(True)
                else:
                    self.editor.move_right(True)
            elif key == "left":
                self.editor.move_left()
            else:
                self.editor.move_right()
        elif key in ("up", "down"):
            mod = info.get("modifiers", 0)
            if mod == 0:
                self._navigate_vertical(key)
            elif mod == 4:
                self.editor.doc_start() if key == "up" else self.editor.doc_end()
            elif mod == 5:
                self.editor.doc_start(True) if key == "up" else self.editor.doc_end(True)
            elif mod == 2 and key == "up":
                # app.message.dequeue: alt+up restores everything queued.
                self._dequeue()
            elif mod == 1:
                self.editor.move_up(True) if key == "up" else self.editor.move_down(True)
        elif key in ("home", "end"):
            mod = info.get("modifiers", 0)
            if mod == 4:
                if key == "home":
                    if self.editor.row == 0 and self.editor.col == 0:
                        # Already at the start of the input: scroll the output to the top.
                        self._view_start = 0
                    else:
                        self.editor.doc_start()
                elif self.editor.row == len(self.editor.lines) - 1 and self.editor.col == len(self.editor.lines[-1]):
                    # Already at the end of the input: scroll the output to the bottom.
                    self._view_start = None
                else:
                    self.editor.doc_end()
            elif mod == 5:
                if key == "home":
                    self.editor.doc_start(True)
                else:
                    self._toggle_search()
            elif mod == 1:
                self.editor.smart_home(True) if key == "home" else self.editor.line_end(True)
            elif mod == 3:
                self.editor.line_start(True) if key == "home" else self.editor.line_end(True)
            elif key == "home":
                self.editor.smart_home()
            else:
                self.editor.line_end()
        elif key == "ctrl+e":
            self.editor.end()
        elif key == "pageup":
            self._scroll_by(-self.terminal.rows // 2)
        elif key == "pagedown":
            self._scroll_by(self.terminal.rows // 2)
        elif key == "wheel_up":
            self._scroll_by(-3)
        elif key == "wheel_down":
            self._scroll_by(3)
        elif key == "mouse_press":
            row = info.get("row", 0) - 1
            col = info.get("col", 1) - 1
            if info.get("button") == 0 and 0 <= row < self._last_th:
                # Mouse tracking is on, so the terminal never sees clicks: a press
                # on an OSC 8 link arms it and a release without dragging opens it
                # (the reference's pressedUrl + openUrl).
                frame_line = self._last_frame[row] if row < len(self._last_frame) else ""
                self._pressed_url = _osc8_link_at_column(frame_line, col)
                if self._pressed_url is None:
                    # Click on a thinking block toggles its visibility (the original's
                    # MouseRegion around the thinking component).
                    # _meta is indexed against the message transcript, which starts
                    # below the startup header in the viewport.
                    line = self._last_start + row - len(self._startup_lines)
                    meta = self.renderer._meta[line] if 0 <= line < len(self.renderer._meta) else None
                    if meta and meta.get("kind") == "thinking":
                        run_key = (meta["msg"], meta["run"])
                        shown = self.renderer._thinking_overrides.get(run_key, self.show_thinking)
                        self.renderer._thinking_overrides[run_key] = not shown
                        self._refresh_transcript()
                abs_line = self._last_start + row
                self._mouse_sel = {"start": (abs_line, col), "end": (abs_line, col)}
                self._mouse_button = 0
            else:
                self._pressed_url = None
                if info.get("button") == 0:
                    self._mouse_sel = None
            self._mouse_button = info.get("button")
        elif key == "mouse_motion":
            sel = self._mouse_sel
            row = info.get("row", 0) - 1
            # Only a held button extends the selection; hover motion (button 3) must
            # not drag a released selection around.
            if sel is not None and self._mouse_button is not None and self._mouse_button < 3:
                if 0 <= row < self._last_th:
                    sel["end"] = (self._last_start + row, info.get("col", 1) - 1)
                    if sel["end"] != sel["start"]:
                        # Dragging past the press point turns the click into a selection.
                        self._pressed_url = None
        elif key == "mouse_release":
            self._mouse_button = None
            if info.get("button") == 0:
                url = self._pressed_url
                self._pressed_url = None
                sel = self._mouse_sel
                if url is not None and sel is not None and sel["start"] == sel["end"]:
                    # A click on a link opens it instead of copying; the selection
                    # is dropped first, like the reference.
                    self._mouse_sel = None
                    open_browser(url)
                # Left release copies the selection (copy-on-select, like the original).
                elif sel is not None:
                    self._copy_selection()
        elif key == "escape":
            if self._slash_menu:
                self._slash_menu = None
            elif self._running_flag:
                # app.interrupt: only meaningful while the agent runs.
                self.session.abort()
                self.status_text = "interrupted"
        elif key == "ctrl+o":
            # app.tools.expand: toggle collapsed tool previews / read output.
            self.tools_expanded = not self.tools_expanded
            self.renderer.expanded = self.tools_expanded
            self._refresh_transcript()
        elif key == "ctrl+a":
            self.editor.select_all()
        elif key == "ctrl+z":
            self.editor.undo()
        elif key == "ctrl+y":
            self.editor.redo()
        elif key == "ctrl+k":
            self.editor.cut_line()
        elif key == "delete_word_left":
            self.editor.delete_word_left()
        elif key == "alt+{":
            self.editor.para_up()
        elif key == "alt+}":
            self.editor.para_down()
        elif key == "ctrl+v":
            self._paste_clipboard()
        elif key == "ctrl+x":
            self._copy_clipboard()
        elif key == "ctrl+c":
            if self._running_flag:
                self.session.abort()
                self.status_text = "interrupted"
            elif self.editor.has_selection():
                # micro convention: with a selection, ctrl+c copies.
                self._copy_to_clipboard(self.editor.selected_text())
        elif key == "ctrl+d":
            if not self.editor.text().strip() and not self._running_flag:
                self.should_exit = True
        elif key == "ctrl+l":
            self._overlay_filter = ""
            self._open_overlay("model")
        elif key == "shift+tab":
            self._cycle_thinking()
        self._update_slash_menu()
        self._mark_dirty()

    # -- slash-command completion menu

    def _slash_command_list(self) -> List[Tuple[str, str]]:
        items = list(BUILTIN_COMMANDS.items())
        for skill in self.session.skills:
            items.append((f"/skill:{skill.name}", skill.description[:60]))
        host = getattr(self.session, "extension_host", None)
        if host is not None:
            for name, cmd in host.get_commands().items():
                items.append((f"/{name}", (cmd.get("description") or "")[:60]))
        return items

    def _navigate_vertical(self, key: str) -> None:
        """Up/down with no modifier: walk the completion menu, else the editor.

        At the first/last visual row the caret stays put; there is no history recall.
        """
        if self._slash_menu:
            if key == "up":
                self._slash_selected = max(0, self._slash_selected - 1)
            else:
                self._slash_selected = min(len(self._slash_menu) - 1, self._slash_selected + 1)
            return
        if key == "up":
            self.editor.move_up()
        else:
            self.editor.move_down()

    def _text_before_caret(self) -> str:
        lines = self.editor.lines
        return "\n".join([*lines[: self.editor.row], lines[self.editor.row][: self.editor.col]])

    def _word_before_caret(self) -> Tuple[str, bool]:
        """The whitespace token the caret sits in, and whether it starts the line."""
        upto = self.editor.lines[self.editor.row][: self.editor.col]
        words = upto.split()
        return (words[-1] if words else ""), len(words) == 1

    def _update_slash_menu(self):
        """Open the command menu for a "/..." token that starts its line.

        Paths are never completed as you type: TAB asks for them (_complete_path).
        """
        # After a completion the menu stays closed until the token is edited again.
        if self._slash_lock:
            self._slash_menu = None
            return
        word, is_first_word = self._word_before_caret()
        if not word.startswith("/") or not is_first_word:
            self._slash_menu = None
            self._slash_kind = None
            self._slash_selected = 0
            return
        token = word[1:]
        candidates = self._slash_command_list()
        filtered = [(name, desc) for name, desc in candidates if name[1:].startswith(token)]
        if token and not filtered:
            filtered = self._fuzzy_matches(candidates, token)
        self._slash_menu = filtered or None
        self._slash_kind = "command" if filtered else None
        self._slash_selected = min(self._slash_selected, max(0, len(filtered) - 1))

    def _fuzzy_matches(self, items: List[Tuple[str, str]], token: str) -> List[Tuple[str, str]]:
        lowered = token.lower()
        scored = []
        for label, desc in items:
            name = label[1:] if label.startswith("/") else label
            hay = name.lower()
            pos = 0
            score = 0
            ok = True
            for ch in lowered:
                idx = hay.find(ch, pos)
                if idx < 0:
                    ok = False
                    break
                score += idx - pos
                pos = idx + 1
            if ok:
                scored.append((score, label, desc))
        scored.sort(key=lambda entry: (entry[0], entry[1]))
        return [(label, desc) for _, label, desc in scored]

    def _path_candidates(self, token: str) -> List[Tuple[str, str]]:
        expanded = os.path.expanduser(token)
        head, tail = os.path.split(expanded)
        search_dir = head if head else "."
        try:
            names = sorted(os.listdir(search_dir))
        except OSError:
            return []
        home = os.path.expanduser("~")
        # A "~/..." token completes to "~/...", not to the spelled-out home directory.
        keeps_home = token.startswith("~") and (expanded == home or expanded.startswith(home + os.sep))
        out = []
        for name in names:
            if not tail and name.startswith("."):
                continue
            if tail and not name.startswith(tail):
                continue
            full = os.path.join(head, name) if head else name
            is_dir = os.path.isdir(os.path.join(search_dir, name))
            value = full + "/" if is_dir else full
            if keeps_home:
                value = "~" + value[len(home) :]
            label = name + "/" if is_dir else name
            out.append((value, label))
        return out[:20]

    def _render_slash_menu(self, width: int) -> List[str]:
        if not self._slash_menu:
            return []
        t = self.theme
        out = []
        for i, (name, description) in enumerate(self._slash_menu[:5]):
            label = f" {name}"
            if description:
                room = max(0, width - _visible_width(label) - 3)
                label += "  " + description[:room]
            if i == self._slash_selected:
                out.append(t.style(label.ljust(width), bg="selectedBg"))
            else:
                out.append(t.style(label, fg="text"))
        return out

    def _accept_slash(self):
        if not self._slash_menu:
            return
        self._replace_word(self._slash_menu[self._slash_selected][0])

    def _replace_word(self, value: str):
        """Swap the token the caret sits in for `value`, then close the menu."""
        line = self.editor.lines[self.editor.row]
        word_start = line[: self.editor.col].rfind(" ") + 1
        self.editor.lines[self.editor.row] = line[:word_start] + value + line[self.editor.col :]
        self.editor._set_col(word_start + len(value))
        self._slash_menu = None
        self._slash_lock = True

    def _complete_path(self):
        """TAB with no menu open: complete the path token under the caret.

        Only tokens that already look like paths ("./x", "~/x", "/x") are candidates;
        a bare word in prose stays as it is.
        """
        if self._slash_lock:
            return
        word, _ = self._word_before_caret()
        if not word or word[0] not in "./~":
            return
        candidates = self._path_candidates(word)
        if len(candidates) == 1:
            self._replace_word(candidates[0][0])
            return
        if candidates:
            self._slash_menu = candidates
            self._slash_kind = "path"
            self._slash_selected = 0
            self._mark_dirty()

    # -- session tree navigation

    def _open_tree_overlay(self):
        sm = self.session.session_manager
        roots = sm.get_tree()
        if not roots:
            self.status_text = "no entries in session"
            self._mark_dirty()
            return
        selector = TreeSelector(
            roots,
            sm.get_leaf_id(),
            self.terminal.rows,
            self.theme,
            self._tree_select,
            self._close_overlay,
            self._tree_label_change,
            initial_filter_mode=self._tree_filter,
        )
        selector.on_copy_text = self._tree_copy
        self.overlay = {"kind": "tree", "items": [], "selected": 0, "selector": selector}

    def _close_overlay(self):
        overlay = self.overlay
        if overlay is not None and overlay["kind"] == "tree":
            # The tree owns its filter mode; remember it for the next time it opens.
            self._tree_filter = overlay["selector"].tree.filter_mode
        self.overlay = None

    def _tree_select(self, entry_id: str):
        self._close_overlay()
        self._tree_jump(entry_id)

    def _tree_copy(self, text: Optional[str]):
        if not text:
            self.status_text = "nothing to copy on this entry"
            return
        self._copy_to_clipboard(text)
        self.status_text = "Copied selected message to clipboard"

    def _tree_label_change(self, entry_id: str, label: Optional[str]):
        try:
            self.session.session_manager.append_label_change(entry_id, label)
        except ValueError as error:
            self.status_text = str(error)
            return
        self.status_text = f"Label: {label}" if label else "Label removed"
    def _tree_jump(self, entry_id: str):
        from ..coding_agent.session_manager import build_session_projection

        sm = self.session.session_manager
        entry = sm.get_entry(entry_id) or {}
        # A user or custom message leaves itself out of the context: the leaf moves to its
        # parent and its text lands in the editor so it can be re-sent as a new branch.
        new_leaf_id = entry_id
        editor_text = None
        if entry.get("type") == "message" and (entry.get("message") or {}).get("role") == "user":
            new_leaf_id = entry.get("parentId")
            editor_text = _message_content_text(entry.get("message") or {})
        elif entry.get("type") == "custom_message":
            new_leaf_id = entry.get("parentId")
            editor_text = _message_content_text({"content": entry.get("content")})
        if new_leaf_id not in sm.by_id:
            self._close_overlay()
            self.status_text = "cannot navigate to this entry"
            self._mark_dirty()
            return
        sm.set_leaf(new_leaf_id)
        projection = build_session_projection(sm.get_entries(), sm.get_leaf_id(), sm.by_id)
        self.session.agent.messages = projection["messages"]
        self._close_overlay()
        if editor_text and not self.editor.text().strip():
            self.editor.set_text(editor_text)
        self.status_text = "Navigated to selected point"
        self._refresh_transcript()
        self._mark_dirty()


    # -- compaction

    def _compact(self):
        if self._running_flag or self._compacting:
            self.status_text = "cannot compact while running"
            return
        self._compacting = True
        self.status_text = "Compacting..."
        self._mark_dirty()

        def run():
            try:
                self.session.compact()
                self.status_text = "compacted"
            except Exception as error:
                self.status_text = str(error)
            finally:
                self._compacting = False
                self._refresh_transcript()
                self._mark_dirty()

        threading.Thread(target=run, daemon=True).start()

    def _maybe_auto_compact(self):
        sm = self.session.settings_manager
        if not sm.compaction_enabled():
            return
        compaction_settings = sm.get("compaction") or {}
        reserve = int(compaction_settings.get("reserveTokens", 16384))
        model = self.session.agent.model
        if model is None:
            return
        window = getattr(model, "context_window", None) or 0
        if window <= 0:
            return
        from ..ai.estimate import estimate_context_tokens

        estimate = estimate_context_tokens(list(self.session.messages))
        if estimate["tokens"] > window - reserve:
            self._compact()

    # -- queued follow-ups and in-app search

    def _queue_followup(self):
        text = self.editor.text().strip()
        if not text and not self._pending_attachments:
            return
        self.editor.clear()
        images, ok = self._take_attachments()
        if not ok:
            self.editor.set_text(text)
            self._mark_dirty()
            return
        images = images or None
        if self._running_flag:
            content = [{"type": "text", "text": text}] + (images or [])
            self.session.follow_up({"role": "user", "content": content, "timestamp": _now()})
            self.status_text = "queued"
        else:
            self._refresh_transcript()
            self._worker = threading.Thread(target=self._run_worker, args=(text, images), daemon=True)
            self._worker.start()
        self._refresh_transcript()
        self._mark_dirty()

    def _queued_messages(self) -> List[Tuple[str, str]]:
        getter = getattr(self.session, "queued_messages", None)
        return list(getter()) if getter else []

    def _dequeue(self):
        """app.message.dequeue: pull everything queued back into the editor."""
        getter = getattr(self.session, "clear_queued_messages", None)
        restored = list(getter()) if getter else []
        if not restored:
            self.status_text = "No queued messages to restore"
            return
        queued_text = "\n\n".join(text for _, text in restored)
        current_text = self.editor.text()
        combined = "\n\n".join(part for part in (queued_text, current_text) if part.strip())
        self.editor.set_text(combined)
        count = len(restored)
        self.status_text = f"Restored {count} queued message{'s' if count > 1 else ''} to editor"
        self._update_slash_menu()
        self._mark_dirty()

    def _toggle_search(self):
        if self._search is None:
            self._search = ""
            self._search_pos = 0
        else:
            self._search = None
        self.renderer._search_query = self._search or None

    def _search_positions(self) -> List[int]:
        query = (self._search or "").lower()
        if not query:
            return []
        return [i for i, line in enumerate(self.transcript) if query in _strip_ansi(line).lower()]

    def _search_advance(self, step: int):
        positions = self._search_positions()
        if not positions:
            return
        self._search_pos = (self._search_pos + step) % len(positions)
        absolute = len(self._startup_lines) + positions[self._search_pos]
        self._view_start = max(0, absolute - max(1, self._last_th // 2))

    def _search_key(self, key: str, info: dict):
        if key == "char":
            self._search += info["char"]
            self._search_pos = 0
        elif key == "backspace":
            self._search = self._search[:-1]
            self._search_pos = 0
        elif key == "enter":
            self._search_advance(1)
        elif key == "newline":
            self._search_advance(-1)
        elif key == "escape":
            self._toggle_search()
            return
        self.renderer._search_query = self._search or None

    def _pending_lines(self, width: int) -> List[str]:
        """Messages waiting on the running turn, plus the in-session search line."""
        t = self.theme
        lines = []
        queued = self._queued_messages()
        if queued:
            lines.append("")
            for kind, text in queued:
                label = "Steering" if kind == "steering" else "Follow-up"
                lines.append(t.fg("dim", _truncate_to_width(f"{label}: {text}", width)))
            lines.append(t.fg("dim", " ↳ Alt+Up to edit all queued messages"))
        if self._search is not None:
            count = len(self._search_positions())
            label = f" search: {self._search}"
            label += f"  ({(self._search_pos % count) + 1}/{count})" if count else "  (no matches)"
            lines.append(t.style(" " + label, fg="muted"))
        return lines

    # -- selector overlays (model / thinking / settings / trust / sessions)

    # The reference's selector hints, with its key names.
    SELECT_HINT = "  Enter to select · Ctrl+S to set as default · Escape/Ctrl+C to cancel"
    MODEL_NOTICE = "Only showing models from configured providers. Use /login to add providers."
    MODEL_VISIBLE = 10

    def _overlay_chrome(self, width: int, body: List[str], title: Optional[str] = None,
                        subtitle: Optional[str] = None, notice: Optional[str] = None,
                        hint: Optional[str] = None) -> List[str]:
        """Border, title, notice, the body, then the hint and the closing border."""
        t = self.theme
        border = t.style("─" * width, fg="border")
        lines = [border, ""]
        if title:
            lines.append(t.bold(title))
            lines.append("")
        if subtitle:
            lines.append(subtitle)
            lines.append("")
        if notice:
            lines.append(t.style(notice, fg="warning"))
            lines.append("")
        lines.extend(body)
        lines.append("")
        if hint:
            lines.append(t.style(hint, fg="dim"))
        lines.append(border)
        return lines



    def _settings_items(self) -> List[Tuple]:
        """The settings the port has, with the reference's labels and descriptions.

        (label, action, current, spans, description, value)
        """
        sm = self.session.settings_manager
        rows = [
            ("Auto-compact", ("compaction",), sm.compaction_enabled(),
             "Automatically compact context when it gets too large",
             "true" if sm.compaction_enabled() else "false"),
            ("Auto-resize images", ("autoresize",), bool((sm.get("images") or {}).get("autoResize", True)),
             "Resize large images to 2000x2000 max for better model compatibility",
             "true" if (sm.get("images") or {}).get("autoResize", True) else "false"),
            ("Show hardware cursor", ("hwcursor",), sm.show_hardware_cursor(),
             "Use the terminal cursor instead of Tau's drawn cursor",
             "true" if sm.show_hardware_cursor() else "false"),
            ("Editor padding", ("padding",), None,
             "Horizontal padding for input editor (0-3)", str(sm.get_editor_padding_x())),
            ("Show thinking", ("showThinking",), bool(sm.show_thinking_block()),
             "Show thinking blocks in assistant responses",
             "true" if sm.show_thinking_block() else "false"),
            ("Quiet startup", ("quiet",), sm.get("quietStartup", False),
             "Disable verbose printing at startup (header: keep only the startup header)",
             str(sm.get("quietStartup", False)).lower()),
            ("Theme", ("theme",), None, "Color theme for the interface", sm.get_theme()),
        ]
        query = self._overlay_filter.lower()
        items = []
        for label, action, current, description, value in rows:
            if query and query not in f"{label} {value}".lower():
                continue
            items.append((label, action, current, None, description, value))
        return items

    def _open_overlay(self, kind: str):
        if kind == "thinking":
            levels = self.session.get_available_thinking_levels()
            current = self.session.get_thinking_level()
            default_level = self.session.settings_manager.get("defaultThinkingLevel")
            items = []
            for level in levels:
                marker = "✓ " if level == current else "  "
                desc = _THINKING_DESCRIPTIONS.get(level, "")
                if level == default_level:
                    desc += " · default"
                # (label, value, current, spans, description) — the label column carries
                # the marker, as SelectList renders it.
                items.append((f"{marker}{level}", level, level == current, None, desc))
        elif kind == "trust":
            from ..coding_agent.trust_manager import get_entry

            cwd = self.session.session_manager.get_cwd()
            current = get_entry(cwd)
            items = [
                ("Trust this project", True, current is True),
                ("Do not trust this project", False, current is False),
            ]
        elif kind == "settings":
            items = self._settings_items()
        elif kind == "tree":
            self._open_tree_overlay()
            return
        elif kind == "sessions":
            query = self._overlay_filter.lower()
            items = []
            for label, path in self._session_candidates():
                if query and query not in label.lower() and query not in path.lower():
                    continue
                items.append((label, path, False))
                if len(items) >= 20:
                    break
            selected = 0
        else:
            items = self._model_items()
        if not items:
            self.overlay = {"kind": kind, "items": [], "selected": 0}
            if kind != "sessions":
                self.status_text = "nothing to select"
            return
        selected = next((i for i, item in enumerate(items) if item[2]), 0)
        self.overlay = {"kind": kind, "items": items, "selected": selected}
    def _model_items(self) -> List[Tuple[str, object, bool, List[Tuple[str, Optional[str]]]]]:
        """The /model list, styled like model-selector.ts: default first, then provider."""
        settings = self.session.settings_manager
        default_provider = settings.get("defaultProvider")
        default_model = settings.get("defaultModel")
        current = self.session.agent.model
        query = self._overlay_filter.lower()

        def is_default(model) -> bool:
            return model.provider == default_provider and model.id == default_model

        models = sorted(
            self.session.model_runtime.get_available_snapshot(),
            key=lambda model: (not is_default(model), model.provider, model.id),
        )
        items = []
        for model in models:
            name = (getattr(model, "name", "") or "").strip()
            haystack = f"{model.provider}/{model.id} {name}".lower()
            if query and query not in haystack:
                continue
            selected = model is current
            spans: List[Tuple[str, Optional[str]]] = [("→ " if selected else "  ", "accent" if selected else None)]
            spans.append(("✓ " if model is current else "  ", "accent"))
            spans.append((model.id, "accent" if selected else None))
            distinct = _distinct_model_name(model.id, name)
            if distinct:
                spans.append((f" ({distinct})", "muted"))
            label = getattr(model, "label", None)
            if label:
                spans.append((f" · {label}", "muted"))
            spans.append((f" [{model.provider}]", "muted"))
            if is_default(model):
                spans.append((" · default", "muted"))
            items.append(("".join(text for text, _ in spans), model, model is current, spans))
        return items
    def _overlay_key(self, key: str, info: dict):
        overlay = self.overlay
        items = overlay["items"]
        if overlay["kind"] in ("sessions", "model", "thinking", "settings"):
            if key == "char":
                self._overlay_filter += info.get("char", "")
                self._open_overlay(overlay["kind"])
                return
            if key == "backspace":
                self._overlay_filter = self._overlay_filter[:-1]
                self._open_overlay(overlay["kind"])
                return
        if overlay["kind"] == "tree":
            overlay["selector"].handle_key(key, info)
            return
        if overlay["kind"] == "thinking" and key == "ctrl+s" and items:
            # app.thinking.save: apply the level and persist it as the global default.
            value = items[overlay["selected"]][1]
            effective = self.session.set_thinking_level(value, persist=True)
            self.overlay = None
            self.status_text = f"Default thinking level: {effective}"
            return
        if overlay["kind"] == "model" and key == "ctrl+s" and items:
            # app.models.save: keep this model as the default for new sessions.
            model = items[overlay["selected"]][1]
            settings = self.session.settings_manager
            settings.set("defaultProvider", model.provider)
            settings.set("defaultModel", model.id)
            self.overlay = None
            self.status_text = f"Default model: {model.provider}/{model.id}"
            return
        if not items:
            if key == "escape":
                self.overlay = None
            return
        if key == "up":
            overlay["selected"] = max(0, overlay["selected"] - 1)
        elif key == "down":
            overlay["selected"] = min(len(items) - 1, overlay["selected"] + 1)
        elif key in ("enter", "tab"):
            selected_value = items[overlay["selected"]][1]
            kind = overlay["kind"]
            self.overlay = None
            if kind == "sessions":
                self._resume_session(selected_value)
            elif kind == "tree":
                self._tree_jump(selected_value)
            else:
                self._apply_overlay(kind, selected_value)
        elif key == "escape":
            self.overlay = None

    def _session_candidates(self) -> List[Tuple[str, str]]:
        from ..coding_agent.session_manager import get_default_session_dir

        directory = get_default_session_dir(self.session.session_manager.get_cwd())
        try:
            names = sorted(os.listdir(directory), reverse=True)
        except OSError:
            names = []
        candidates = []
        for name in names:
            if not name.endswith(".jsonl"):
                continue
            path = os.path.join(directory, name)
            candidates.append((self._session_label(path), path))
        return candidates

    def _session_label(self, path: str) -> str:
        from ..coding_agent.session_manager import load_entries_from_file

        cwd = None
        name = None
        timestamp = None
        for entry in load_entries_from_file(path):
            etype = entry.get("type")
            if etype == "session":
                cwd = entry.get("cwd")
                timestamp = entry.get("timestamp")
            elif etype == "session_info" and entry.get("name"):
                name = entry.get("name")
            if cwd and name:
                break
        base = os.path.basename(cwd) if cwd else "?"
        stamp = str(timestamp or "")[:16].replace("T", " ")
        return f"{name or base}  {stamp}"

    def _resume_session(self, path: str):
        from ..coding_agent.agent_session import create_agent_session
        from ..coding_agent.session_manager import SessionManager

        manager = SessionManager.open(path)
        session = create_agent_session(
            cwd=manager.get_cwd(),
            session_manager=manager,
            settings_manager=self.session.settings_manager,
            model_runtime=self.session.model_runtime,
            agent_dir=self.session.agent_dir,
            no_context_files=self.session.no_context_files,
            load_extensions=getattr(self.session, "load_extensions", True),
            no_role_prompt=getattr(self.session, "no_role_prompt", False),
        )
        session.subscribe(self._on_session_event)
        self.session = session
        self.streaming_message = None
        self._refresh_transcript()
        self._mark_dirty()

    def _apply_overlay(self, kind: str, value):
        if kind == "thinking":
            effective = self.session.set_thinking_level(value)
            self.status_text = f"Thinking level: {effective}"
        elif kind == "settings":
            self._settings_action(value[0])
            self._open_overlay("settings")
            return
        elif kind == "trust":
            from ..coding_agent.trust_manager import set_entries

            cwd = self.session.session_manager.get_cwd()
            set_entries([(os.path.realpath(cwd), value)])
            self.status_text = (
                f"Saved trust decision: {'trusted' if value else 'untrusted'}."
                " Restart for this to take effect."
            )
        elif kind == "model":
            self.session.agent.model = value
            self.session.session_manager.append_model_change(value.provider, value.id)
            # Clamp the recorded level to what the new model supports (setThinkingLevel
            # records a session entry only when the effective level changes).
            self.session.set_thinking_level(self.session.get_thinking_level())
            self.status_text = f"model: {value.provider}/{value.id}"

    def _settings_action(self, action: str):
        sm = self.session.settings_manager
        if action == "theme":
            sm.set("theme", "light" if sm.get_theme() == "dark" else "dark")
            self.theme = load_theme(sm.get_theme())
            self.renderer.theme = self.theme
            self._startup_lines = self._build_startup_lines()
        elif action == "padding":
            sm.set_editor_padding_x((sm.get_editor_padding_x() + 1) % 4)
        elif action == "hwcursor":
            sm.set_show_hardware_cursor(not sm.show_hardware_cursor())
        elif action == "quiet":
            sm.set("quietStartup", not sm.get("quietStartup", False))
        elif action == "compaction":
            sm.set_nested("compaction", "enabled", not sm.compaction_enabled())
        elif action == "showThinking":
            self.show_thinking = not self.show_thinking
            sm.set("showThinkingBlock", self.show_thinking)
            self.renderer.show_thinking = self.show_thinking
            # Per-run clicks are individual choices; the global switch overrides them.
            self.renderer._thinking_overrides.clear()
        elif action == "autoresize":
            images = dict(sm.get("images") or {})
            images["autoResize"] = not bool(images.get("autoResize", True))
            sm.set("images", images)
        # Transcript lines are pre-rendered strings, so a settings change that alters
        # their content needs a rebuild, not just a redraw.
        self._transcript_stale = True
        self._mark_dirty()

    def _cycle_thinking(self):
        levels = self.session.get_available_thinking_levels()
        if len(levels) <= 1:
            self.status_text = "this model does not support thinking levels"
            return
        current = self.session.get_thinking_level()
        index = levels.index(current) if current in levels else 0
        nxt = levels[(index + 1) % len(levels)]
        effective = self.session.set_thinking_level(nxt)
        self.status_text = f"Thinking level: {effective}"

    def _render_overlay(self, width: int) -> List[str]:
        overlay = self.overlay
        if overlay is None:
            return []
        if overlay["kind"] == "tree":
            return overlay["selector"].render(width)
        t = self.theme
        kind = overlay["kind"]
        items = overlay["items"]
        if not items:
            empty = {
                "sessions": "  No other sessions found",
                "model": "  No matching models",
            }.get(kind, "  nothing to select")
            return self._overlay_chrome(width, [t.style(empty, fg="muted")], **_OVERLAY_TITLES.get(kind, {}))

        visible = self.MODEL_VISIBLE if kind == "model" else 9
        selected = overlay["selected"]
        start = max(0, min(selected - visible // 2, len(items) - visible))
        end = min(start + visible, len(items))

        body: List[str] = []
        if kind in ("model", "thinking", "sessions", "settings"):
            body.append(t.style(">", fg="accent") + self._overlay_filter)
            body.append("")
        if kind == "settings":
            body.extend(self._settings_rows(items, selected, start, end, width))
        elif kind == "thinking":
            # SelectList's two-column layout: a label column sized to the widest entry,
            # then the description in muted text.
            primary = self._select_column_width([item for item in items], width)
            for i in range(start, end):
                item = items[i]
                label, description = item[0], (item[4] if len(item) > 4 else "")
                body.append(self._select_row(label, description, i == selected, primary, width))
        else:
            for i in range(start, end):
                item = items[i]
                spans = item[3] if len(item) > 3 else None
                if spans is None:
                    row = t.style(item[0], fg="text")
                else:
                    row = "".join(t.fg(token, text) if token else text for text, token in spans)
                if i == selected:
                    pad = " " * max(0, width - _visible_width(row))
                    body.append(t.style(row + pad, bg="selectedBg"))
                else:
                    body.append(row)

        if end < len(items) or start > 0:
            body.append(t.style(f"  ({selected + 1}/{len(items)})", fg="muted"))
        if kind == "model":
            model = items[selected][1]
            name = (getattr(model, "name", "") or "").strip()
            if name:
                body.append("")
                body.append(t.style(f"  Model Name: {name}", fg="muted"))

        return self._overlay_chrome(width, body, **_OVERLAY_TITLES.get(kind, {}))

    # SettingsList layout (tau-tui components/settings-list.ts): a label column sized to
    # the widest label, the value after it, then the selected row's description.
    SETTINGS_LABEL_WIDTH = 36

    def _settings_rows(self, items: List[Tuple], selected: int, start: int, end: int, width: int) -> List[str]:
        t = self.theme
        label_width = min(self.SETTINGS_LABEL_WIDTH, max((_visible_width(item[0]) for item in items), default=0))
        rows: List[str] = []
        for i in range(start, end):
            label, _action, _current, _spans, _description, value = items[i]
            is_selected = i == selected
            prefix = t.fg("accent", "→ ") if is_selected else "  "
            padded = label + " " * max(0, label_width - _visible_width(label))
            label_text = t.fg("accent", padded) if is_selected else padded
            value_text = t.fg("accent", value) if is_selected else t.fg("muted", value)
            rows.append(prefix + label_text + "  " + value_text)
        description = items[selected][4] if selected < len(items) else ""
        if description:
            rows.append("")
            for line in _split_wrappable(description, _visible_width, max(1, width - 4)):
                rows.append(t.style("  " + line, fg="dim"))
        return rows

    # SelectList column layout (tau-tui components/select-list.ts).
    PRIMARY_COLUMN_GAP = 2
    MIN_DESCRIPTION_WIDTH = 10
    PRIMARY_COLUMN_MIN = 12
    PRIMARY_COLUMN_MAX = 32

    def _select_column_width(self, items: List[Tuple], width: int) -> int:
        widest = max((_visible_width(item[0]) + self.PRIMARY_COLUMN_GAP for item in items), default=0)
        return max(self.PRIMARY_COLUMN_MIN, min(self.PRIMARY_COLUMN_MAX, widest))

    def _select_row(self, label: str, description: str, selected: bool, primary: int, width: int) -> str:
        t = self.theme
        prefix = t.fg("accent", "→ ") if selected else "  "
        prefix_width = 2
        effective = max(1, min(primary, width - prefix_width - 4))
        max_primary = max(1, effective - self.PRIMARY_COLUMN_GAP)
        value = label if _visible_width(label) <= max_primary else label[:max_primary]
        value_width = _visible_width(value)
        spacing = " " * max(1, effective - value_width)
        if not description or width <= 40:
            return prefix + (t.fg("accent", value) if selected else value)
        description_start = prefix_width + value_width + len(spacing)
        remaining = width - description_start - 2
        if remaining <= self.MIN_DESCRIPTION_WIDTH:
            return prefix + (t.fg("accent", value) if selected else value)
        head = t.fg("accent", value) if selected else value
        return prefix + head + t.fg("muted", spacing + description[:remaining])


    # -- slash commands

    def _handle_command(self, text: str) -> bool:
        """Returns True if the text was a command (handled), False otherwise."""
        if not text.startswith("/"):
            return False
        parts = text[1:].split(maxsplit=1)
        cmd = "/" + parts[0] if parts else "/"
        arg = parts[1] if len(parts) > 1 else ""
        t = self.theme
        if cmd in ("/quit", "/exit", "/q"):
            self.should_exit = True
        elif cmd == "/help":
            self._show_help()
        elif cmd == "/new":
            self._new_session()
        elif cmd == "/clear":
            self.transcript = []
            self._view_start = None
        elif cmd == "/thinking":
            available = self.session.get_available_thinking_levels()
            if arg:
                wanted = arg.strip().lower()
                match = next((level for level in available if level.lower() == wanted), None)
                if match:
                    effective = self.session.set_thinking_level(match)
                    self.status_text = f"Thinking level: {effective}"
                else:
                    self.status_text = f'Unknown thinking level "{arg}". Available levels: {", ".join(available)}.'
            else:
                self._open_overlay("thinking")
        elif cmd == "/settings":
            self._open_overlay("settings")
        elif cmd == "/trust":
            self._open_overlay("trust")
        elif cmd == "/model":
            self._overlay_filter = ""
            self._open_overlay("model")
        elif cmd == "/name":
            if arg:
                self.session.session_manager.append_session_info(arg)
                self.status_text = f"session name: {arg}"
            else:
                self.status_text = "usage: /name <name>"
        elif cmd == "/session":
            self._show_session_info()
        elif cmd == "/compact":
            self._compact()
        elif cmd == "/mcp":
            self._show_mcp_status()
        elif cmd == "/tree":
            self._open_overlay("tree")
        elif cmd == "/resume":
            self._overlay_filter = ""
            self._open_overlay("sessions")
        elif cmd == "/attach":
            self._attach_files(arg)
        else:
            host = getattr(self.session, "extension_host", None)
            ext_cmd = host.get_commands().get(cmd[1:]) if host is not None else None
            if ext_cmd is not None and ext_cmd.get("handler") is not None:
                try:
                    ext_cmd["handler"](arg, host.make_context())
                except Exception as error:
                    self.status_text = f"{cmd} failed: {error}"
            else:
                self.status_text = f"unknown command: {cmd} (try /help)"
        self._mark_dirty()
        return True

    def _take_attachments(self) -> Tuple[List[dict], bool]:
        """Pop files queued via /attach into user-content blocks. The bool is
        False when a queued file could not be read."""
        if not self._pending_attachments:
            return [], True
        paths = self._pending_attachments
        self._pending_attachments = []
        try:
            return _attachment_blocks(paths), True
        except OSError as error:
            self.status_text = f"attach failed: {error}"
            return [], False

    def _attach_files(self, arg: str):
        """/attach <path> [path ...]: queue files for the next non-command prompt."""
        if not arg.strip():
            self.status_text = "usage: /attach <path> [path ...]"
            return
        try:
            parts = shlex.split(arg)
        except ValueError:
            parts = arg.split()
        paths = []
        for raw in parts:
            path = os.path.expanduser(raw)
            if not os.path.isfile(path):
                self.status_text = f"attach: not a file: {raw}"
                return
            paths.append(path)
        self._pending_attachments.extend(paths)
        names = ", ".join(os.path.basename(p) for p in paths)
        count = len(self._pending_attachments)
        self.status_text = f"attached {names} ({count} queued for the next prompt)"

    def _footer_model(self) -> str:
        model = self.session.agent.model
        if model is None:
            return "no model"
        provider = getattr(model, "provider", None)
        mid = getattr(model, "id", None)
        return f"{provider}/{mid}" if provider and mid else str(mid)

    def _show_help(self):
        lines = ["Commands:"]
        for name, desc in BUILTIN_COMMANDS.items():
            lines.append(f"  {name:<12} {desc}")
        lines.append("")
        lines.append("Enter sends · Ctrl+J or Shift+Enter newline · Alt+Enter queues a follow-up")
        lines.append("Alt+Up restores queued messages into the input")
        lines.append("Ctrl+C interrupt · Ctrl+D quit · Ctrl+L model · Shift+Tab thinking")
        lines.append("Ctrl+Home / Ctrl+End jump to the top / bottom of the output")
        self.transcript = [self.theme.style(line, fg="text") for line in lines]
        self._view_start = None
        self._mark_dirty()

    def _show_session_info(self):
        sm = self.session.session_manager
        info = [
            f"Session: {sm.get_session_id()}",
            f"File: {sm.get_session_file() or '(in memory)'}",
            f"Cwd: {self.session.cwd}",
            f"Entries: {sm.get_entry_count()}",
            f"Messages: {len(self.session.messages)}",
            f"Model: {self._footer_model()}",
            f"Thinking: {self.session.get_thinking_level()}",
        ]
        self.transcript = [self.theme.style(line, fg="text") for line in info]
        self._view_start = None
        self._mark_dirty()
    def _show_mcp_status(self):
        manager = getattr(self.session, "mcp", None)
        if manager is None:
            lines = ["MCP is disabled for this session (--no-mcp)."]
        else:
            manager.wait_for_startup(timeout_ms=2000)
            lines = manager.format_status().split("\n")
        self.transcript = [self.theme.style(line, fg="text") for line in lines]
        self._view_start = None
        self._mark_dirty()


    def _new_session(self):
        from ..coding_agent.session_manager import SessionManager

        self.session.session_manager.new_session()
        self.session.agent.messages = []
        self.transcript = []
        self._view_start = None
        self.status_text = "new session"
        self._mark_dirty()

    # -- main loop

    def run(self, initial_message: Optional[str] = None):
        self.terminal.setup()
        self.terminal.enter_alt_screen()
        # OSC window title, like the original's updateTerminalTitle.
        self.terminal.write(f"\x1b]0;τ - {os.path.basename(self.session.cwd)}\x07")
        # Ask the terminal for its text-area pixel size so images can be scaled
        # to cells; the reply arrives as input and is consumed in the loop.
        self.terminal.write("\x1b[14t")
        try:
            self._refresh_transcript()
            if initial_message:
                self._submit_initial(initial_message)
            self._loop()
        finally:
            manager = getattr(self.session, "mcp", None)
            if manager is not None:
                manager.close()
            self.terminal.exit_alt_screen()
            self.terminal.teardown()
            for wake_fd in (self._wake_r, self._wake_w):
                try:
                    os.close(wake_fd)
                except OSError:
                    pass

    def _submit_initial(self, text: str):
        self._worker = threading.Thread(target=self._run_worker, args=(text,), daemon=True)
        self._worker.start()

    def _loop(self):
        first = True
        while not self.should_exit:
            active = self._running_flag or self._compacting
            if first or self._dirty.is_set() or active:
                self._dirty.clear()
                try:
                    self._render()
                except Exception:
                    import traceback

                    traceback.print_exc(file=sys.stderr)
            first = False
            # The wake pipe interrupts the wait as soon as an event marks dirty,
            # so streaming updates render per event instead of per poll window.
            # While the agent runs, redraw on the spinner cadence so the Loader keeps
            # animating even when no session events arrive (e.g. during a request upload).
            readable, _, _ = select.select([sys.stdin, self._wake_r], [], [], 0.08 if active else 0.5)
            if self._wake_r in readable:
                try:
                    os.read(self._wake_r, 4096)
                except OSError:
                    pass
            if self._dirty.is_set():
                continue
            if sys.stdin in readable:
                try:
                    data = os.read(sys.stdin.fileno(), 4096)
                except OSError:
                    break
                if not data:
                    break
                reply = re.search(rb"\x1b\[4;(\d+);(\d+)t", data)
                if reply:
                    height_px, width_px = int(reply.group(1)), int(reply.group(2))
                    rows, cols = self.terminal.rows, self.terminal.cols
                    if rows and cols and width_px >= cols * 3 and height_px >= rows * 5:
                        self.renderer.cell_size = (width_px / cols, height_px / rows)
                    data = re.sub(rb"\x1b\[4;\d+;\d+t", b"", data)
                    if not data:
                        continue
                self.parser.feed(data.decode("utf-8", errors="replace"))
                while True:
                    key_event = self.parser.next_key()
                    if key_event is None:
                        if self.parser.buffer == "\x1b":
                            # A lone Escape with nothing following it in this read is
                            # the interrupt key (terminals send sequences in one write).
                            self.parser.buffer = ""
                            self._handle_key("escape", {})
                        break
                    key, info = key_event
                    self._handle_key(key, info)
            # If the editor has a pending command on submit, handle it.
        # Drain a moment for the worker.
        if self._worker and self._running_flag:
            self._worker.join(timeout=5)


def _now() -> int:
    import time

    return int(time.time() * 1000)
