"""Unicode LaTeX rendering for the TUI.

Port of reference/tau-tui/src/latex.ts (minus the multi-line layout engine:
fractions and scripts render inline, as the reference does in non-display
mode). render_latex() returns None when it hits a construct it cannot render,
and the caller then keeps the raw `$...$` source.
"""

from __future__ import annotations

import re
from typing import Optional

from .latex_tables import (
    ACCENTS,
    BLACKBOARD,
    DISPLAY_LIMIT_SYMBOLS,
    FONT_SWITCH_COMMANDS,
    IGNORED_COMMANDS,
    LIMIT_OPERATORS,
    NAMED_OPERATORS,
    NEGATIVE_SPACING_COMMANDS,
    PLAIN_WRAPPERS,
    RELATION_COMMANDS,
    SIZE_COMMANDS,
    SPACING_COMMANDS,
    SUBSCRIPTS,
    SUPERSCRIPTS,
    SYMBOLS,
)


class Unsupported(Exception):
    pass


def _replace_chars(value: str, table: dict) -> Optional[str]:
    out = []
    for ch in value:
        replacement = table.get(ch)
        if replacement is None:
            return None
        out.append(replacement)
    return "".join(out)


def _normalize_script_value(value: str) -> str:
    return re.sub(r"\s*([=+-])\s*", r"\1", value.strip())


def _format_script(value: str, kind: str) -> str:
    value = _normalize_script_value(value)
    unicode = _replace_chars(value, SUBSCRIPTS if kind == "sub" else SUPERSCRIPTS)
    if unicode is not None:
        return unicode
    prefix = "_" if kind == "sub" else "^"
    if len(value) == 1 or (kind == "sub" and value.isalpha() and value.isascii()):
        return f"{prefix}{value}"
    return f"{prefix}({value})"


def _format_fraction(numerator: str, denominator: str) -> str:
    numerator = numerator.strip()
    denominator = denominator.strip()
    simple_num = bool(re.match(r"^[\w.]+$", numerator, re.UNICODE))
    simple_den = bool(re.match(r"^[\d.]+$", denominator, re.UNICODE)) or len(denominator) == 1
    return f"{numerator if simple_num else f'({numerator})'}/{denominator if simple_den else f'({denominator})'}"


def _format_root(value: str, symbol: str = "√") -> str:
    value = value.strip()
    if re.match(r"^[\w.]+$", value, re.UNICODE):
        return f"{symbol}{value}"
    return f"{symbol}({value})"


def _normalize_output(value: str) -> str:
    return re.sub(r"[ \t]+", " ", value).strip()


class _Parser:
    def __init__(self, source: str, display: bool):
        self.source = source
        self.pos = 0
        self.display = display

    def parse(self) -> str:
        result: list = []
        while self.pos < len(self.source):
            ch = self.source[self.pos]
            if ch == "\\":
                result.append(self.parse_command())
            elif ch in "^_":
                self.pos += 1
                while result and result[-1].endswith(" "):
                    result[-1] = result[-1].rstrip()
                result.append(self.parse_scripts(ch))
            elif ch.isspace():
                self.pos += 1
                while self.pos < len(self.source) and self.source[self.pos].isspace():
                    self.pos += 1
                result.append(" ")
            elif ch in "=<>":
                while result and result[-1].endswith(" "):
                    result[-1] = result[-1].rstrip()
                result.append(f" {ch} ")
                self.pos += 1
            elif ch == "&":
                self.pos += 1
            elif ch == "~":
                self.pos += 1
                result.append(" ")
            else:
                result.append(ch)
                self.pos += 1
        return "".join(result)

    def parse_scripts(self, marker: str) -> str:
        scripts = {}
        order = []
        for m in (marker, None):
            if m is None:
                nxt = self.pos
                while nxt < len(self.source) and self.source[nxt].isspace():
                    nxt += 1
                if nxt >= len(self.source) or self.source[nxt] not in "^_":
                    break
                if self.source[nxt] == marker:
                    break
                m = self.source[nxt]
                self.pos = nxt + 1
            kind = "sub" if m == "_" else "sup"
            scripts[kind] = self.parse_argument()
            order.append(kind)
        out = []
        for kind in order:
            value = scripts.get(kind, "")
            out.append(_format_script(value, kind))
        return "".join(out)

    def parse_argument(self) -> str:
        while self.pos < len(self.source) and self.source[self.pos].isspace():
            self.pos += 1
        if self.pos >= len(self.source):
            raise Unsupported()
        if self.source[self.pos] == "{":
            depth = 0
            start = self.pos
            while self.pos < len(self.source):
                c = self.source[self.pos]
                if c == "\\":
                    self.pos += 2
                    continue
                if c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                    if depth == 0:
                        inner = self.source[start + 1 : self.pos]
                        self.pos += 1
                        return _Parser(inner, self.display).parse()
                self.pos += 1
            raise Unsupported()
        ch = self.source[self.pos]
        if ch == "\\":
            return self.parse_command()
        self.pos += 1
        return ch

    def parse_command(self) -> str:
        self.pos += 1
        if self.pos >= len(self.source):
            raise Unsupported()
        ch = self.source[self.pos]
        if not ch.isalpha():
            self.pos += 1
            if ch in ",:;!":
                return ""
            if ch == "\\":
                return "\n"
            return ch
        match = re.match(r"[A-Za-z]+", self.source[self.pos :])
        command = match.group(0)
        self.pos += len(command)

        if command in SPACING_COMMANDS:
            return " "
        if command in NEGATIVE_SPACING_COMMANDS:
            return ""
        if command in FONT_SWITCH_COMMANDS or command in IGNORED_COMMANDS:
            return ""
        if command in ("left", "middle", "right"):
            if self.pos < len(self.source) and self.source[self.pos] == ".":
                self.pos += 1
            return ""
        if command in ("frac", "dfrac", "tfrac"):
            numerator = self.parse_argument()
            denominator = self.parse_argument()
            return _format_fraction(numerator, denominator)
        if command == "sqrt":
            degree = self.parse_optional_argument()
            value = self.parse_argument()
            if degree is None or degree == "2":
                return _format_root(value)
            if degree == "3":
                return _format_root(value, "∛")
            if degree == "4":
                return _format_root(value, "∜")
            return f"{_format_script(degree, 'sup')}{_format_root(value)}"
        if command in ("boxed", "fbox"):
            return f"[{self.parse_argument().strip()}]"
        if command in ("binom", "dbinom", "tbinom"):
            return f"({self.parse_argument()} choose {self.parse_argument()})"
        if command in ACCENTS:
            value = self.parse_argument()
            return value + ACCENTS[command] if len(value) == 1 else f"{command}({value})"
        if command == "mathbb":
            value = self.parse_argument()
            return "".join(BLACKBOARD.get(c, c) for c in value)
        if command == "operatorname":
            starred = self.pos < len(self.source) and self.source[self.pos] == "*"
            if starred:
                self.pos += 1
            return self.parse_argument().strip()
        if command in ("mod", "bmod"):
            return " mod "
        if command in ("pmod", "pod"):
            value = self.parse_argument().strip()
            return f" (mod {value})" if command == "pmod" else f" ({value})"
        if command in ("overset", "stackrel"):
            upper = self.parse_argument()
            value = self.parse_argument().strip()
            return f"{value}{_format_script(upper, 'sup')}"
        if command == "underset":
            lower = self.parse_argument()
            value = self.parse_argument().strip()
            return f"{value}{_format_script(lower, 'sub')}"
        if command in PLAIN_WRAPPERS:
            value = self.parse_argument()
            return value if command.startswith("text") or command == "mbox" else value.strip()
        if command == "begin":
            return self.parse_environment()
        if command in LIMIT_OPERATORS:
            return self.parse_limits(SYMBOLS.get(command, command))
        symbol = SYMBOLS.get(command)
        if symbol is not None:
            if command in DISPLAY_LIMIT_SYMBOLS:
                return self.parse_limits(symbol)
            if command in ("cdot", "times") or command in RELATION_COMMANDS:
                return f" {symbol} "
            return symbol
        if command in NAMED_OPERATORS:
            return command
        if command in SIZE_COMMANDS:
            return ""
        raise Unsupported()

    def parse_optional_argument(self) -> Optional[str]:
        nxt = self.pos
        while nxt < len(self.source) and self.source[nxt].isspace():
            nxt += 1
        if nxt >= len(self.source) or self.source[nxt] != "[":
            return None
        end = self.source.find("]", nxt)
        if end < 0:
            raise Unsupported()
        value = self.source[nxt + 1 : end]
        self.pos = end + 1
        return value

    def parse_limits(self, symbol: str) -> str:
        out = symbol
        for _ in range(2):
            nxt = self.pos
            while nxt < len(self.source) and self.source[nxt].isspace():
                nxt += 1
            if nxt >= len(self.source) or self.source[nxt] not in "^_":
                break
            marker = self.source[nxt]
            self.pos = nxt + 1
            out += _format_script(self.parse_argument(), "sub" if marker == "_" else "sup")
        return out

    def parse_environment(self) -> str:
        match = re.match(r"\s*\{([A-Za-z*]+)\}", self.source[self.pos :])
        if not match:
            raise Unsupported()
        env = match.group(1)
        self.pos += match.end()
        end = self.source.find(f"\\end{{{env}}}", self.pos)
        if end < 0:
            raise Unsupported()
        inner = self.source[self.pos : end]
        self.pos = end + len(env) + 6
        if env in ("matrix", "pmatrix", "bmatrix", "vmatrix", "cases"):
            rows = [row.strip() for row in re.split(r"\\\\|;", inner) if row.strip()]
            return "  ".join(_Parser(row, self.display).parse() for row in rows)
        return _Parser(inner, self.display).parse()


def render_latex(source: str, display: bool = False) -> Optional[str]:
    try:
        out = _normalize_output(_Parser(source, display).parse())
    except Unsupported:
        return None
    return out or None