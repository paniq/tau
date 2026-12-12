"""Port of tau-ai/src/utils/streaming-json.ts and json-parse.ts.

Incremental, tolerant parsing of JSON text that arrives in pieces (streamed
tool-call arguments). `append()` reads each piece once; `snapshot()` returns
the value of the text read so far. Snapshots never change once returned.
"""

from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass, field
from typing import Any, Optional, Union

JsonValue = Any

MAX_REPORTED_DEPTH = 32
CREDIT_PER_APPEND = 256
CREDIT_PER_CHARACTER = 8
MAX_PENDING_SCALAR_LENGTH = 64

NUMBER_RE = re.compile(r"^-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?$")
NUMBER_NO_EXP_DIGITS_RE = re.compile(r"^(-?(?:0|[1-9]\d*)(?:\.\d+)?)[eE][+-]?$")
LITERALS = [("true", True), ("false", False), ("null", None)]

SIMPLE_ESCAPES = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}


@dataclass
class _Slot:
    kind: str  # "root" | "member" | "element"
    key: Optional[str] = None
    index: Optional[int] = None


ROOT_SLOT = _Slot("root")


@dataclass
class _Frame:
    container: Any
    slot: Optional[_Slot]
    path: Optional[list]
    reports_inside: bool
    size: int = 0
    key: Optional[str] = None
    phase: str = "key"  # key | colon | value | comma


@dataclass
class _OpenString:
    target: str  # "key" | "value"
    slot: Optional[_Slot]
    text: str = ""
    escape: str = ""
    path: Optional[list] = None
    change: Optional[dict] = None


def _is_hex_digit(ch: str) -> bool:
    return ("0" <= ch <= "9") or ("a" <= ch <= "f") or ("A" <= ch <= "F")


def _is_delimiter(ch: str) -> bool:
    return ch in ' \t\n\r,:{}[]" '


def _scalar_value(token: str):
    for literal, value in LITERALS:
        if token == literal:
            return value, True
    if NUMBER_RE.match(token):
        return (float(token) if ("." in token or "e" in token or "E" in token) else int(token)), True
    return None, False


def _pending_scalar_value(token: str):
    for literal, value in LITERALS:
        if literal.startswith(token):
            return value
    if NUMBER_RE.match(token):
        return float(token) if ("." in token or "e" in token or "E" in token) else int(token)
    m = NUMBER_NO_EXP_DIGITS_RE.match(token)
    if m:
        return float(m.group(1))
    return None


def _set_member(members: dict, key: str, value) -> None:
    members[key] = value


class StreamingJsonParser:
    """Incremental, tolerant JSON parser; port of StreamingJsonParser."""

    def __init__(self) -> None:
        self._root = None
        self._has_root = False
        self._done = False
        self._stack: list[_Frame] = []
        self._string: Optional[_OpenString] = None
        self._scalar = ""
        self._scalar_slot: Optional[_Slot] = None
        self._path_cost = 0
        self._credit = 0
        self._dirty = False
        self._snapshot = None
        self._has_snapshot = False
        self._changes: list[dict] = []

    def append(self, text: str) -> list[dict]:
        self._credit += CREDIT_PER_APPEND + CREDIT_PER_CHARACTER * len(text)
        self._changes = []
        if self._string is not None:
            self._string.change = None
        index = 0
        while index < len(text) and not self._done:
            open_ = self._string
            if open_ is not None:
                index = self._read_string(open_, text, index)
            elif self._scalar != "":
                index = self._read_scalar(text, index)
            else:
                self._structural(text[index])
                index += 1
        return self._changes

    def snapshot(self):
        if not self._dirty:
            return self._snapshot if self._has_snapshot else None
        pending = self._pending_scalar()
        cost = self._path_cost + (0 if pending is None else 1)
        if cost > self._credit:
            return self._snapshot if self._has_snapshot else None
        self._credit -= cost
        self._dirty = False
        self._snapshot = self._copy_open_path(pending)
        self._has_snapshot = True
        return self._snapshot

    # -- internals

    def _read_string(self, open_: _OpenString, text: str, start: int) -> int:
        run_start = start
        index = start
        while index < len(text):
            ch = text[index]
            if open_.escape != "":
                if self._continue_escape(open_, ch):
                    run_start = index + 1
                    index += 1
                    continue
                run_start = index
            if ch == '"':
                if index > run_start:
                    self._append_string(open_, text[run_start:index])
                self._end_string(open_)
                return index + 1
            if ch == "\\":
                if index > run_start:
                    self._append_string(open_, text[run_start:index])
                open_.escape = "\\"
                run_start = index + 1
            index += 1
        if len(text) > run_start:
            self._append_string(open_, text[run_start:])
        return len(text)

    def _read_scalar(self, text: str, start: int) -> int:
        end = start
        while end < len(text) and not _is_delimiter(text[end]):
            end += 1
        if end > start:
            self._scalar += text[start:end]
            if self._scalar_slot is not None:
                self._dirty = True
        if end < len(text):
            self._end_scalar()
        return end

    def _structural(self, char: str) -> None:
        if char in " \t\n\r":
            return
        if char == '"':
            self._start_string()
            return
        if char in "{[":
            self._open_container({} if char == "{" else [])
            return
        if char in "}]":
            self._close_container()
            return
        if char == ":":
            frame = self._stack[-1] if self._stack else None
            if frame is not None and not isinstance(frame.container, list) and frame.phase == "colon":
                frame.phase = "value"
            return
        if char == ",":
            frame = self._stack[-1] if self._stack else None
            if frame is not None:
                frame.phase = "value" if isinstance(frame.container, list) else "key"
            return
        self._scalar = char
        self._scalar_slot = self._value_slot()
        if self._scalar_slot is not None:
            self._dirty = True

    def _value_slot(self) -> Optional[_Slot]:
        frame = self._stack[-1] if self._stack else None
        if frame is None:
            return ROOT_SLOT if not self._has_root else None
        if isinstance(frame.container, list):
            return _Slot("element", index=len(frame.container))
        if frame.phase in ("value", "colon") and frame.key is not None:
            return _Slot("member", key=frame.key)
        return None

    def _start_string(self) -> None:
        frame = self._stack[-1] if self._stack else None
        if frame is not None and not isinstance(frame.container, list) and frame.phase in ("key", "comma"):
            self._string = _OpenString("key", None)
            return
        slot = self._value_slot()
        path = self._reported_path(slot)
        self._string = _OpenString("value", slot, path=path)
        self._place(slot, "")
        if path is not None:
            self._string.change = self._report({"kind": "set", "path": path, "value": ""})

    def _reported_path(self, slot: Optional[_Slot]) -> Optional[list]:
        if slot is None:
            return None
        if slot.kind == "root":
            return []
        frame = self._stack[-1]
        if not frame.reports_inside:
            return None
        return [*frame.path, slot.key if slot.kind == "member" else slot.index]

    def _report(self, change: dict) -> dict:
        self._changes.append(change)
        return change

    def _continue_escape(self, open_: _OpenString, char: str) -> bool:
        if open_.escape == "\\":
            decoded = SIMPLE_ESCAPES.get(char)
            if decoded is not None:
                open_.escape = ""
                self._append_string(open_, decoded)
                return True
            if char == "u":
                open_.escape = "\\u"
                return True
            open_.escape = ""
            self._append_string(open_, "\\")
            return False
        if _is_hex_digit(char):
            open_.escape += char
            if len(open_.escape) < 6:
                return True
            decoded = chr(int(open_.escape[2:], 16))
            open_.escape = ""
            self._append_string(open_, decoded)
            return True
        literal = open_.escape
        open_.escape = ""
        self._append_string(open_, literal)
        return False

    def _append_string(self, open_: _OpenString, text: str) -> None:
        open_.text += text
        if open_.target != "value":
            return
        self._place(open_.slot, open_.text)
        if open_.path is None:
            return
        change = open_.change
        if change is not None and self._changes and self._changes[-1] is change:
            if change["kind"] == "set":
                change["value"] = change["value"] + text
            else:
                change["text"] += text
            return
        open_.change = self._report({"kind": "append", "path": open_.path, "text": text})

    def _end_string(self, open_: _OpenString) -> None:
        self._string = None
        frame = self._stack[-1] if self._stack else None
        if open_.target == "key":
            if frame is None:
                return
            frame.key = open_.text
            frame.phase = "colon"
            return
        self._value_ended(frame)

    def _end_scalar(self) -> None:
        token = self._scalar
        slot = self._scalar_slot
        self._scalar = ""
        self._scalar_slot = None
        value, ok = _scalar_value(token)
        if ok:
            self._place(slot, value)
            path = self._reported_path(slot)
            if path is not None:
                self._report({"kind": "set", "path": path, "value": value})
        self._value_ended(self._stack[-1] if self._stack else None)

    def _pending_scalar(self):
        slot = self._scalar_slot
        token = self._scalar
        if slot is None or token == "" or len(token) > MAX_PENDING_SCALAR_LENGTH:
            return None
        value = _pending_scalar_value(token)
        return None if value is None else {"slot": slot, "value": value}

    def _open_container(self, container) -> None:
        slot = self._value_slot()
        path = self._reported_path(slot)
        self._place(slot, container)
        self._stack.append(
            _Frame(
                container=container,
                slot=slot,
                path=path,
                reports_inside=path is not None and len(path) < MAX_REPORTED_DEPTH,
                phase="value" if isinstance(container, list) else "key",
            )
        )
        self._path_cost += 1
        self._dirty = True
        if path is not None:
            self._report({"kind": "set", "path": path, "value": [] if isinstance(container, list) else {}})

    def _close_container(self) -> None:
        frame = self._stack.pop() if self._stack else None
        if frame is None:
            return
        self._path_cost -= frame.size + 1
        self._dirty = True
        if frame.path is not None and not frame.reports_inside:
            self._report({"kind": "set", "path": frame.path, "value": frame.container})
        self._value_ended(self._stack[-1] if self._stack else None)

    def _value_ended(self, frame: Optional[_Frame]) -> None:
        if frame is None:
            if self._has_root:
                self._done = True
            return
        frame.phase = "comma"

    def _place(self, slot: Optional[_Slot], value) -> None:
        if slot is None:
            return
        self._dirty = True
        if slot.kind == "root":
            self._root = value
            self._has_root = True
            return
        frame = self._stack[-1]
        if slot.kind == "element":
            elements = frame.container
            if slot.index >= len(elements):
                # Python lists reject index == len assignment (JS auto-extends); append instead.
                while len(elements) < slot.index:
                    elements.append(None)
                elements.append(value)
                frame.size += 1
                self._path_cost += 1
            else:
                elements[slot.index] = value
            return
        members = frame.container
        if slot.key not in members:
            frame.size += 1
            self._path_cost += 1
        _set_member(members, slot.key, value)

    def _copy_open_path(self, pending):
        if not self._stack:
            if pending is not None and pending["slot"].kind == "root":
                return pending["value"]
            return self._root if self._has_root else None
        child = None
        child_slot = None
        has_child = False
        for depth in range(len(self._stack) - 1, -1, -1):
            frame = self._stack[depth]
            copy = frame.container[:] if isinstance(frame.container, list) else dict(frame.container)
            if depth == len(self._stack) - 1 and pending is not None:
                _set_slot(copy, pending["slot"], pending["value"])
            if has_child:
                _set_slot(copy, child_slot, child)
            child = copy
            child_slot = frame.slot
            has_child = True
        if has_child and child_slot is not None and child_slot.kind == "root":
            return child
        return self._root if self._has_root else None


def _set_slot(container, slot: _Slot, value) -> None:
    if slot.kind == "element":
        if slot.index >= len(container):
            while len(container) < slot.index:
                container.append(None)
            container.append(value)
        else:
            container[slot.index] = value
    elif slot.kind == "member":
        _set_member(container, slot.key, value)


class ToolCallArgumentsStream:
    """Port of ToolCallArgumentsStream: raw text + partial arguments for one streaming tool call."""

    def __init__(self) -> None:
        self._text = ""
        self._parser = StreamingJsonParser()
        self._snapshot = None
        self._has_snapshot = False
        self._arguments: dict = {}

    @property
    def text(self) -> str:
        return self._text

    def append(self, delta: str) -> dict:
        self._text += delta
        self._parser.append(delta)
        return self._partial()

    def replace(self, text: str):
        if text.startswith(self._text):
            delta = text[len(self._text):]
            return {"delta": delta, "arguments": self._partial() if delta == "" else self.append(delta)}
        self._text = ""
        self._parser = StreamingJsonParser()
        return {"delta": None, "arguments": self.append(text)}

    def finish(self):
        return parse_tool_call_arguments(self._text)

    def _partial(self) -> dict:
        snapshot = self._parser.snapshot()
        if self._has_snapshot and snapshot is self._snapshot:
            return self._arguments
        self._snapshot = snapshot
        self._has_snapshot = True
        self._arguments = (
            snapshot if isinstance(snapshot, dict) else {}
        )
        return self._arguments


# ---------------------------------------------------------------- json-parse.ts port

VALID_JSON_ESCAPES = set('"\\bfnrt/')


def _is_control_character(ch: str) -> bool:
    cp = ord(ch)
    return 0x00 <= cp <= 0x1F


def _escape_control_character(ch: str) -> str:
    return {
        "\b": "\\b",
        "\f": "\\f",
        "\n": "\\n",
        "\r": "\\r",
        "\t": "\\t",
    }.get(ch, "\\u%04x" % ord(ch))


def repair_json(json_text: str) -> str:
    repaired = []
    in_string = False
    index = 0
    n = len(json_text)
    while index < n:
        char = json_text[index]
        if not in_string:
            repaired.append(char)
            if char == '"':
                in_string = True
            index += 1
            continue
        if char == '"':
            repaired.append(char)
            in_string = False
            index += 1
            continue
        if char == "\\":
            next_char = json_text[index + 1] if index + 1 < n else None
            if next_char is None:
                repaired.append("\\\\")
                index += 1
                continue
            if next_char == "u":
                unicode_digits = json_text[index + 2:index + 6]
                if re.match(r"^[0-9a-fA-F]{4}$", unicode_digits):
                    repaired.append("\\u" + unicode_digits)
                    index += 6
                    continue
            if next_char in VALID_JSON_ESCAPES:
                repaired.append("\\" + next_char)
                index += 2
                continue
            repaired.append("\\\\")
            index += 1
            continue
        repaired.append(_escape_control_character(char) if _is_control_character(char) else char)
        index += 1
    return "".join(repaired)


def parse_json_with_repair(json_text: str):
    try:
        return json.loads(json_text)
    except Exception as error:
        repaired = repair_json(json_text)
        if repaired != json_text:
            return json.loads(repaired)
        raise error


def parse_tool_call_arguments(json_text: Optional[str]):
    if not json_text or not json_text.strip():
        return {"arguments": {}}
    try:
        parsed = parse_json_with_repair(json_text)
        if not isinstance(parsed, dict):
            raise ValueError("Tool arguments must be a JSON object")
        return {"arguments": parsed}
    except Exception as error:
        msg = str(error)
        return {
            "arguments": {},
            "argumentsError": f"{msg}\n\nReceived arguments:\n{json_text}",
        }


def parse_streaming_json(partial_json: Optional[str]):
    if not partial_json or partial_json.strip() == "":
        return {}
    try:
        return parse_json_with_repair(partial_json)
    except Exception:
        # partial-json fallback: use the tolerant incremental parser instead.
        parser = StreamingJsonParser()
        parser.append(partial_json)
        result = parser.snapshot()
        return result if isinstance(result, dict) else {}