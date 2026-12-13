"""Theme loading and ANSI styling for the Python TUI.

Loads the shipped dark/light theme JSON and resolves its tokens to RGB, matching
tau's theme structure (vars -> colors). Colors emit 24-bit ANSI escapes.
"""

from __future__ import annotations

import json
import os
import re
from typing import Dict, Optional, Tuple

from .okhsl import parse_color

RGB = Tuple[int, int, int]

_ESCAPE_RE = re.compile(r"\x1b\[[\x20-\x2f]*[\x30-\x3f]*[@-~]|\x1b\][^\x07]*\x07|\x1b[@-Z\\-_]")


def visible_width(text: str) -> int:
    """Length of `text` in terminal columns, ignoring escape sequences."""
    return len(_ESCAPE_RE.sub("", text))


class Theme:
    def __init__(self, colors: Dict[str, RGB], name: str = "dark"):
        self.colors = colors
        self.name = name
        self._truecolor = True

    def color(self, token: str) -> Optional[RGB]:
        return self.colors.get(token)

    def fg(self, token: str, text: str) -> str:
        rgb = self.colors.get(token)
        if rgb is None or not self._truecolor:
            return text
        r, g, b = rgb
        return f"\x1b[38;2;{r};{g};{b}m{text}\x1b[39m"

    def bg(self, token: str, text: str) -> str:
        rgb = self.colors.get(token)
        if rgb is None or not self._truecolor:
            return text
        r, g, b = rgb
        return f"\x1b[48;2;{r};{g};{b}m{text}\x1b[49m"
    def bold(self, text: str) -> str:
        return f"\x1b[1m{text}\x1b[22m"

    def italic(self, text: str) -> str:
        return f"\x1b[3m{text}\x1b[23m"

    def style(self, text: str, fg: Optional[str] = None, bg: Optional[str] = None,
              bold: bool = False, dim: bool = False, italic: bool = False, underline: bool = False,
              strikethrough: bool = False) -> str:
        prefix = ""
        if bold:
            prefix += "\x1b[1m"
        if dim:
            prefix += "\x1b[2m"
        if italic:
            prefix += "\x1b[3m"
        if underline:
            prefix += "\x1b[4m"
        if strikethrough:
            prefix += "\x1b[9m"
        if fg:
            rgb = self.colors.get(fg)
            if rgb and self._truecolor:
                prefix += f"\x1b[38;2;{rgb[0]};{rgb[1]};{rgb[2]}m"
        if bg:
            rgb = self.colors.get(bg)
            if rgb and self._truecolor:
                prefix += f"\x1b[48;2;{rgb[0]};{rgb[1]};{rgb[2]}m"
        if not prefix:
            return text
        return f"{prefix}{text}\x1b[0m"


def _resolve_value(value, vars_map: Dict[str, str]):
    if isinstance(value, str) and value in vars_map:
        return vars_map[value]
    return value


def load_theme(name: str = "dark") -> Theme:
    theme_dir = os.path.join(
        os.environ.get("TAU_PACKAGE_DIR", "/home/lritter/.tau/agent/install/releases/1.9.0/node_modules/@duangle/tau-coding-agent"),
        "dist", "modes", "interactive", "theme",
    )
    path = os.path.join(theme_dir, f"{name}.json")
    data = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        data = {}

    vars_map: Dict[str, str] = {}
    for var_name, var_value in (data.get("vars") or {}).items():
        vars_map[var_name] = var_value

    colors: Dict[str, RGB] = {}
    for token, value in (data.get("colors") or {}).items():
        resolved = _resolve_value(value, vars_map)
        rgb = parse_color(resolved) if isinstance(resolved, str) else None
        if rgb is not None:
            colors[token] = rgb

    # Sensible fallbacks so the TUI still renders if a token is missing.
    defaults = {
        "text": (222, 224, 225),
        "muted": (160, 164, 178),
        "dim": (128, 132, 145),
        "border": (120, 130, 200),
        "borderMuted": (110, 114, 128),
        "accent": (167, 152, 215),
        "success": (104, 183, 141),
        "error": (234, 127, 129),
        "warning": (205, 154, 34),
        "userMessageBg": (33, 59, 73),
        "userMessageText": (222, 224, 225),
        "thinkingText": (150, 154, 168),
        "selectedBg": (33, 59, 73),
        "toolPendingBg": (50, 52, 60),
        "toolSuccessBg": (38, 74, 58),
        "toolErrorBg": (82, 45, 47),
        "toolTitle": (222, 224, 225),
        "toolOutput": (160, 164, 178),
        "mdHeading": (205, 154, 34),
        "mdLink": (140, 160, 220),
        "mdCode": (167, 152, 215),
        "mdCodeBlock": (104, 183, 141),
        "bashMode": (108, 190, 150),
    }
    for token, rgb in defaults.items():
        colors.setdefault(token, rgb)

    return Theme(colors, name)