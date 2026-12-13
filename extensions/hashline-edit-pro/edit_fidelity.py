"""Port of src/edit-fidelity.ts — post-edit hints about silent character damage.

When an edit rewrites a line, lookalike Unicode characters (NBSP for space,
en-dash for hyphen, fullwidth punctuation, ...) can be silently lost or
swapped, trailing whitespace can vanish, indentation can shrink, and blank
separators can be displaced. ``fidelity_hints`` inspects the original and
result content plus the edit's diff spans and emits at most
``MAX_FIDELITY_HINTS`` notices; ``annotate_literal_escape_hints`` and
``dedupe_literal_escape_hints`` post-process the hint list so a literal
``\\n`` written as text is reported once, at its locations.
"""

from __future__ import annotations

import re
import unicodedata

from .hashline.alphabet import HASH_CLASS
from .hashline.hash import HASH_SEP
from .hashline.hasher import canon
from .utils import is_blank_line, split_lines

REPLACEMENT_CHAR = "\ufffd"

# JS's \p{Default_Ignorable_Code_Point}: the Cf category plus a handful of
# non-Cf members (combining marks, Hangul filler, unassigned FFF0-FFF8).
_DI_EXTRA_CODEPOINTS = frozenset({0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5})


def _is_default_ignorable(ch: str) -> bool:
    if unicodedata.category(ch) == "Cf":
        return True
    code = ord(ch)
    if code in _DI_EXTRA_CODEPOINTS:
        return True
    return 0xFFF0 <= code <= 0xFFF8


LOOKALIKE_SPACE_RE = re.compile("[\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]")
LOOKALIKE_DASH_RE = re.compile("[\u2010-\u2015\u2212]")
LOOKALIKE_QUOTE_RE = re.compile("[\u2018\u2019\u201c\u201d]")

FULLWIDTH_PUNCT_RANGES = [
    (0xFF01, 0xFF0F),
    (0xFF1A, 0xFF20),
    (0xFF3B, 0xFF40),
    (0xFF5B, 0xFF5E),
]

IDEOGRAPHIC_PUNCT_SUBSTITUTES = {
    "\u3001": ",",
    "\u3002": ".",
    "\uff61": ".",
    "\uff64": ",",
}

FULLWIDTH_PUNCT_SUBSTITUTES = {
    chr(code): chr(code - 0xFEE0)
    for start, end in FULLWIDTH_PUNCT_RANGES
    for code in range(start, end + 1)
}

LOOKALIKE_PUNCT_RE = re.compile(
    "["
    + "".join(f"{chr(start)}-{chr(end)}" for start, end in FULLWIDTH_PUNCT_RANGES)
    + "".join(IDEOGRAPHIC_PUNCT_SUBSTITUTES)
    + "]"
)

MAX_FIDELITY_HINTS = 3
INSERT_REFERENCE_WINDOW = 12
INDENT_REFERENCE_WINDOW = 1
SIMILARITY_RUN = 10
INDENT_SIMILARITY_RUN = 14
INSERT_GRAM_BUDGET = 200_000

# JS \w is ASCII-only; the port must not widen it to Unicode word chars.
CALL_HEAD_RE = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*(?:\.[A-Za-z_$][A-Za-z0-9_$]*)*\s*\(")

LITERAL_ESCAPE_HINT_PREFIX = "[H_LITERAL_ESCAPE] "
LITERAL_ESCAPE_TEXT_RE = re.compile(r'^\[H_LITERAL_ESCAPE\] [^:]*: "(.*)" written as literal text$')
MAX_LITERAL_ESCAPE_ROWS = 3
LITERAL_ESCAPE_DETAIL_RE = re.compile(r'^\[H_LITERAL_ESCAPE\] [^:]*: "(.*?)" written as literal text(?: \((.*)\))?\.?$')
LITERAL_ESCAPE_ANCHOR_RE = re.compile(rf"({HASH_CLASS})\u2502")
UNICODE_LOST_DETAIL_RE = re.compile(rf'^\[H_UNICODE_LOST\] ({HASH_CLASS})\u2502 missing "([^"]*)"')

LOOKALIKE_SUBSTITUTES = {
    "\u00a0": " ",
    "\u1680": " ",
    "\u2000": " ",
    "\u2001": " ",
    "\u2002": " ",
    "\u2003": " ",
    "\u2004": " ",
    "\u2005": " ",
    "\u2006": " ",
    "\u2007": " ",
    "\u2008": " ",
    "\u2009": " ",
    "\u200a": " ",
    "\u202f": " ",
    "\u205f": " ",
    "\u3000": " ",
    "\u2010": "-",
    "\u2011": "-",
    "\u2012": "-",
    "\u2013": "-",
    "\u2014": "-",
    "\u2015": "-",
    "\u2212": "-",
    "\u2018": "'",
    "\u2019": "'",
    "\u201c": '"',
    "\u201d": '"',
    **FULLWIDTH_PUNCT_SUBSTITUTES,
    **IDEOGRAPHIC_PUNCT_SUBSTITUTES,
}

# JS String.prototype.trim strips exactly this whitespace set; Python's
# str.strip()/isspace() would also strip \x1c-\x1f, \x85 and friends.
_JS_WS_CODEPOINTS = frozenset(
    {0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x20, 0xA0, 0xFEFF, 0x2028, 0x2029,
     0x1680, 0x202F, 0x205F, 0x3000}
    | set(range(0x2000, 0x200B))
)


def _js_trim_end(line: str) -> str:
    end = len(line)
    while end > 0 and ord(line[end - 1]) in _JS_WS_CODEPOINTS:
        end -= 1
    return line[:end]


def _js_trim_start(line: str) -> str:
    start = 0
    while start < len(line) and ord(line[start]) in _JS_WS_CODEPOINTS:
        start += 1
    return line[start:]


def _utf16_len(text: str) -> int:
    return sum(2 if ord(ch) > 0xFFFF else 1 for ch in text)


def _at(seq, index):
    """seq[index] with JS semantics: out-of-range (incl. negative) -> None."""
    if seq is None or index is None or index < 0 or index >= len(seq):
        return None
    return seq[index]


def _has_text_char(gram: str) -> bool:
    return any(unicodedata.category(ch)[0] in "LN" for ch in gram)


def is_fidelity_sensitive_char(ch: str) -> bool:
    return (
        ch == REPLACEMENT_CHAR
        or _is_default_ignorable(ch)
        or LOOKALIKE_SPACE_RE.match(ch) is not None
        or LOOKALIKE_DASH_RE.match(ch) is not None
        or LOOKALIKE_QUOTE_RE.match(ch) is not None
        or LOOKALIKE_PUNCT_RE.match(ch) is not None
    )


def format_char_escape(ch: str) -> str:
    code = ord(ch)
    if code <= 0xFFFF:
        return f"\\u{code:04x}"
    pair = code - 0x10000
    return f"\\u{0xD800 + (pair >> 10):04x}\\u{0xDC00 + (pair & 0x3FF):04x}"


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def _hidden_char_hint(ch: str, reference, live_anchor, reference_anchor) -> str:
    column = reference["line"].index(ch) + 1
    escape = format_char_escape(ch)
    located = (
        "the replaced row had it at col " + str(column)
        if reference_anchor is None
        else f"{reference_anchor}{HASH_SEP} has it at col {column}"
    )
    if live_anchor is None:
        return f'[H_UNICODE_LOST] "{escape}" missing; {located}.'
    return f'[H_UNICODE_LOST] {live_anchor}{HASH_SEP} missing "{escape}"; {located}.'


def _with_chars_restored(line: str, chars, replacement_for) -> str:
    out = line
    for ch in chars:
        out = out.replace(ch, replacement_for(ch))
    return out


def _is_deliberate_char_fix(old_line: str, new_line: str, lost_chars) -> bool:
    if not lost_chars:
        return False
    if _with_chars_restored(old_line, lost_chars, lambda ch: LOOKALIKE_SUBSTITUTES.get(ch, "")) == new_line:
        return True
    return _with_chars_restored(old_line, lost_chars, lambda ch: "") == new_line


def _contains_sensitive_char(line: str) -> bool:
    return (
        REPLACEMENT_CHAR in line
        or any(is_fidelity_sensitive_char(ch) for ch in line)
    )


def _normalize_sensitive_chars(line: str) -> str:
    return "".join("?" if is_fidelity_sensitive_char(ch) else ch for ch in line)


def _sensitive_stripped(line: str) -> str:
    return "".join(ch for ch in line if not is_fidelity_sensitive_char(ch))


def _is_lookalike_swap(old_char: str, new_char: str) -> bool:
    if is_fidelity_sensitive_char(old_char) and is_fidelity_sensitive_char(new_char):
        return True
    return LOOKALIKE_SUBSTITUTES.get(new_char) == old_char


def _shares_fidelity_class(left: str, right: str) -> bool:
    if left == REPLACEMENT_CHAR or right == REPLACEMENT_CHAR:
        return is_fidelity_sensitive_char(left) or is_fidelity_sensitive_char(right)
    return (
        (_is_default_ignorable(left) and _is_default_ignorable(right))
        or (LOOKALIKE_SPACE_RE.match(left) is not None and LOOKALIKE_SPACE_RE.match(right) is not None)
        or (LOOKALIKE_DASH_RE.match(left) is not None and LOOKALIKE_DASH_RE.match(right) is not None)
        or (LOOKALIKE_QUOTE_RE.match(left) is not None and LOOKALIKE_QUOTE_RE.match(right) is not None)
        or (LOOKALIKE_PUNCT_RE.match(left) is not None and LOOKALIKE_PUNCT_RE.match(right) is not None)
        or LOOKALIKE_SUBSTITUTES.get(left) == right
    )


def _find_substitute(ch: str, reference, payload):
    reference_chars = list(reference["line"])
    column = reference_chars.index(ch)
    visible_reference = _sensitive_stripped(reference["line"])
    best = None
    best_rank = None  # (echo, aligned, distance)
    for index, line in enumerate(payload):
        candidate_chars = list(line)
        echo = _sensitive_stripped(line) == visible_reference
        same_length = len(candidate_chars) == len(reference_chars)
        for at, candidate in enumerate(candidate_chars):
            if candidate == ch or not _shares_fidelity_class(ch, candidate):
                continue
            rank = (echo, same_length and at == column, abs(at - column))
            if best_rank is not None and not _prefer_substitute(rank, best_rank):
                continue
            best_rank = rank
            best = {"value": candidate, "payloadIndex": index, "column": at + 1}
    return best


def _prefer_substitute(candidate, best) -> bool:
    if best is None:
        return True
    if candidate[0] != best[0]:
        return candidate[0]
    if candidate[1] != best[1]:
        return candidate[1]
    return candidate[2] < best[2]


def _swapped_char_pair(old_line: str, new_line: str):
    old_chars = list(old_line)
    new_chars = list(new_line)
    if len(old_chars) != len(new_chars):
        return None
    swapped = None
    for index, (old_char, new_char) in enumerate(zip(old_chars, new_chars)):
        if old_char == new_char:
            continue
        if not _is_lookalike_swap(old_char, new_char):
            return None
        if swapped is None:
            swapped = {"oldChar": old_char, "newChar": new_char, "column": index + 1}
    return swapped


def _swapped_candidate(line: str, matches, span_start: int, span_end: int):
    candidates = []
    for match in matches:
        if match["line"] == line:
            continue
        swapped = _swapped_char_pair(match["line"], line)
        if swapped is None:
            continue
        candidates.append({"reference": {"line": match["line"], "index": match["index"]}, "swapped": swapped})
    in_span = [c for c in candidates if span_start <= c["reference"]["index"] <= span_end]
    return in_span[0] if in_span else (candidates[0] if candidates else None)


def _swapped_char_hint(swapped, live_anchor, reference_anchor) -> str:
    new_escape = format_char_escape(swapped["newChar"])
    old_escape = format_char_escape(swapped["oldChar"])
    if live_anchor is None:
        label = "the replaced line" if reference_anchor is None else f"{reference_anchor}{HASH_SEP}"
        return (
            f'[H_UNICODE_SWAPPED] "{new_escape}" at col {swapped["column"]} '
            f"where {label} has \"{old_escape}\"."
        )
    reference_note = (
        f'; expected "{old_escape}"' if reference_anchor is None
        else f'; {reference_anchor}{HASH_SEP} has "{old_escape}"'
    )
    return (
        f'[H_UNICODE_SWAPPED] {live_anchor}{HASH_SEP} has "{new_escape}" '
        f'at col {swapped["column"]}{reference_note}.'
    )


def _trailing_whitespace_hint(old_line: str, new_line: str, anchor) -> str:
    old_trail = _utf16_len(old_line) - _utf16_len(_js_trim_end(old_line))
    new_trail = _utf16_len(new_line) - _utf16_len(_js_trim_end(new_line))
    column = _utf16_len(_js_trim_end(new_line)) + 1
    label = "the replaced line" if anchor is None else f"{anchor}{HASH_SEP}"
    return (
        f"[H_TRAILING_WHITESPACE] {_plural(new_trail, 'trailing whitespace character')} "
        f"at col {column}; {label} had {old_trail}."
    )


def _leading_whitespace(line: str) -> str:
    trimmed = _js_trim_start(line)
    return line[: len(line) - len(trimmed)]


def _same_call_head(payload_line: str, reference_line: str) -> bool:
    left = CALL_HEAD_RE.match(_js_trim_start(payload_line))
    right = CALL_HEAD_RE.match(_js_trim_start(reference_line))
    if left is None or right is None:
        return False
    return left.group(0) == right.group(0)


def _indent_mismatch_hint(payload_line: str, reference, new_anchor, reference_anchor):
    payload_indent = _leading_whitespace(payload_line)
    reference_indent = _leading_whitespace(reference["line"])
    if len(payload_indent) >= len(reference_indent) or not reference_indent.startswith(payload_indent):
        return None
    grams = _gram_set([payload_line], INDENT_SIMILARITY_RUN)
    shares_long_run = grams is not None and _shares_run(reference["line"], grams, INDENT_SIMILARITY_RUN)
    if not shares_long_run and not _same_call_head(payload_line, reference["line"]):
        return None
    count = _plural(len(payload_indent), "leading whitespace character")
    reference_label = "the nearby line" if reference_anchor is None else f"neighboring line {reference_anchor}{HASH_SEP}"
    new_label = "new line" if new_anchor is None else f"new line {new_anchor}{HASH_SEP}"
    return f"[H_INDENT_MISMATCH] {new_label} has {count}; {reference_label} has {len(reference_indent)}."


def _reference_rows(lines, start: int, end: int):
    start_index = max(0, start - INSERT_REFERENCE_WINDOW)
    stop_index = min(len(lines) - 1, end + INSERT_REFERENCE_WINDOW)
    return [{"line": lines[index], "index": index} for index in range(start_index, stop_index + 1)]


def _separator_moved_hint(old_lines, anchor_index: int, carried, payload, anchor):
    if carried is None or len(payload) < 2:
        return None
    anchor_line = _at(old_lines, anchor_index) or ""
    if not anchor_line.strip():
        return None
    if carried == 0:
        if anchor_index + 1 >= len(old_lines) or not is_blank_line(old_lines[anchor_index + 1]):
            return None
        if not (_at(payload, 0) or "").strip():
            return None
        side = "after"
    elif carried == len(payload):
        if anchor_index == 0 or not is_blank_line(old_lines[anchor_index - 1]):
            return None
        if not (_at(payload, len(payload) - 1) or "").strip():
            return None
        side = "before"
    else:
        return None
    label = "the anchor line" if anchor is None else f"{anchor}{HASH_SEP}"
    return (
        f"[H_SEPARATOR_MOVED] blank separator {'above' if side == 'before' else 'below'} {label} "
        f"was displaced; add a blank line {side} {label} if unintended."
    )


def _gram_set(lines, size: int, require_text: bool = False):
    grams = set()
    total = 0
    for line in lines:
        total += len(line)
        if total > INSERT_GRAM_BUDGET:
            return None
        for index in range(len(line) - size + 1):
            gram = line[index : index + size]
            if require_text and not _has_text_char(gram):
                continue
            grams.add(gram)
    return grams


def _shares_run(line: str, grams, size: int) -> bool:
    for index in range(len(line) - size + 1):
        if line[index : index + size] in grams:
            return True
    return False


def _literal_escape_column(line: str, escape: str) -> int:
    index = line.find(escape)
    return 1 if index < 0 else index + 1


def _literal_escape_hint_rows(result_content: str, spans, result_hashes, escape: str):
    new_lines = split_lines(result_content)
    rows = []
    offset = 0
    for span in sorted(spans, key=lambda s: s["start"]):
        removed_count = span["end"] - span["start"] + 1 if span["end"] >= span["start"] else 0
        inserted = new_lines[span["start"] + offset : span["start"] + offset + span["replacementCount"]]
        for index, line in enumerate(inserted):
            if span.get("carry") == index:
                continue
            if escape not in line:
                continue
            result_index = span["start"] + offset + index
            if 0 <= result_index < len(result_hashes):
                rows.append({"line": line, "index": result_index})
        offset += span["replacementCount"] - removed_count
    return rows


def annotate_literal_escape_hints(hints, result_content: str, spans, result_hashes):
    if not spans:
        return hints
    out = []
    for hint in hints:
        if not hint.startswith(LITERAL_ESCAPE_HINT_PREFIX):
            out.append(hint)
            continue
        match = LITERAL_ESCAPE_TEXT_RE.match(hint)
        escape = match.group(1) if match else None
        if not escape:
            out.append(hint)
            continue
        rows = _literal_escape_hint_rows(result_content, spans, result_hashes, escape)
        if not rows:
            out.append(hint)
            continue
        if len(rows) > MAX_LITERAL_ESCAPE_ROWS:
            out.append(f"{hint} on {_plural(len(rows), 'row')}; undo_last_change if unintended.")
            continue
        locations = ", ".join(
            f"{result_hashes[row['index']]}{HASH_SEP} col {_literal_escape_column(row['line'], escape)}"
            for row in rows
        )
        out.append(f"{hint} ({locations}).")
    return out


def dedupe_literal_escape_hints(hints):
    suppressed = set()
    for hint in hints:
        literal = LITERAL_ESCAPE_DETAIL_RE.match(hint)
        if literal is None:
            continue
        escape = literal.group(1) or ""
        for anchor_match in LITERAL_ESCAPE_ANCHOR_RE.finditer(literal.group(2) or ""):
            suppressed.add(f"{anchor_match.group(1)}\0{escape}")
    if not suppressed:
        return list(hints)
    out = []
    for hint in hints:
        lost = UNICODE_LOST_DETAIL_RE.match(hint)
        if lost is None or f"{lost.group(1)}\0{lost.group(2)}" not in suppressed:
            out.append(hint)
    return out


def _separator_lost_hint(old_lines, span, original_hashes=None):
    if span["replacementCount"] != 0 or span["end"] < span["start"]:
        return None
    before_index = span["start"] - 1
    after_index = span["end"] + 1
    if before_index < 0 or after_index >= len(old_lines):
        return None
    for index in range(span["start"], span["end"] + 1):
        if not is_blank_line(old_lines[index]):
            return None
    if is_blank_line(old_lines[before_index]) or is_blank_line(old_lines[after_index]):
        return None
    before = _at(original_hashes, before_index)
    after = _at(original_hashes, after_index)
    if before is None or after is None:
        return None
    return (
        f"[H_SEPARATOR_LOST] deletion removed {_plural(span['end'] - span['start'] + 1, 'blank line')} "
        f"between {before}{HASH_SEP} and {after}{HASH_SEP}."
    )


def fidelity_hints(
    original_content: str,
    result_content: str,
    spans,
    original_hashes=None,
    options=None,
):
    if not spans:
        return []
    options = options or {}
    result_hashes = options.get("resultHashes")
    indent_hints_enabled = options.get("indentHints") is not False
    separator_moved_enabled = options.get("separatorMoved") is True

    old_lines = split_lines(original_content)
    new_lines = split_lines(result_content)
    hints: list = []
    seen = set()

    sensitive_index = None

    def sensitive_lines():
        nonlocal sensitive_index
        if sensitive_index is None:
            sensitive_index = {}
            for index, line in enumerate(old_lines):
                if not _contains_sensitive_char(line):
                    continue
                key = _normalize_sensitive_chars(line)
                sensitive_index.setdefault(key, []).append({"line": line, "index": index})
        return sensitive_index

    offset = 0
    spans_sorted = sorted(spans, key=lambda s: s["start"])

    def removed_by_any_span(index: int) -> bool:
        return any(index >= c["start"] and index <= c["end"] for c in spans_sorted)

    for span in spans_sorted:
        removed_count = span["end"] - span["start"] + 1 if span["end"] >= span["start"] else 0
        removed = old_lines[span["start"] : span["end"] + 1] if removed_count > 0 else []
        inserted = new_lines[span["start"] + offset : span["start"] + offset + span["replacementCount"]]

        if removed and inserted:
            carried = span.get("carry")
            payload = inserted if carried is None else [
                line for index, line in enumerate(inserted) if index != carried
            ]
            payload_text = "\n".join(payload)

            if carried is None:
                references = [{"line": line, "index": span["start"] + index} for index, line in enumerate(removed)]
            else:
                references = _reference_rows(old_lines, span["start"], span["end"])

            insert_gate = None if carried is None else (_gram_set(payload, SIMILARITY_RUN, True) or set())

            def result_index_for_payload(payload_index: int, span=span, carried=carried, offset=offset) -> int:
                if carried is not None and payload_index >= carried:
                    return span["start"] + offset + payload_index + 1
                return span["start"] + offset + payload_index

            def reference_survives(reference, span=span, carried=carried, inserted=inserted) -> bool:
                if (
                    carried is not None
                    and reference["index"] == span["start"]
                    and _at(inserted, carried) == _at(old_lines, reference["index"])
                ):
                    return True
                return not removed_by_any_span(reference["index"])

            def live_anchor_for_payload(payload_index: int):
                return _at(result_hashes, result_index_for_payload(payload_index))

            def payload_index_sharing_run(line: str, payload=payload) -> int:
                grams = _gram_set([_sensitive_stripped(line)], SIMILARITY_RUN)
                if grams is None:
                    return -1
                for payload_index, candidate in enumerate(payload):
                    if _shares_run(_sensitive_stripped(candidate), grams, SIMILARITY_RUN):
                        return payload_index
                return -1

            def live_anchor_for_reference(reference, span=span, carried=carried, removed=removed, payload=payload):
                shared = payload_index_sharing_run(reference["line"])
                if shared >= 0:
                    return live_anchor_for_payload(shared)
                if carried is not None or len(removed) != len(payload):
                    return None
                payload_index = reference["index"] - span["start"]
                if 0 <= payload_index < len(payload):
                    return live_anchor_for_payload(payload_index)
                return None

            def reference_anchor_for(reference):
                return _at(original_hashes, reference["index"]) if reference_survives(reference) else None

            swap_keys = set()
            swaps = []
            for payload_index, line in enumerate(payload):
                if not _contains_sensitive_char(line):
                    continue
                matches = sensitive_lines().get(_normalize_sensitive_chars(line), []) + references
                candidate = _swapped_candidate(line, matches, span["start"], span["end"])
                if candidate is None:
                    continue
                key = f"{candidate['reference']['index']}:{candidate['swapped']['oldChar']}"
                if key in swap_keys:
                    continue
                swap_keys.add(key)
                swaps.append({**candidate, "liveAnchor": live_anchor_for_payload(payload_index)})

            missing = {}
            for reference in references:
                if insert_gate is not None and not _shares_run(reference["line"], insert_gate, SIMILARITY_RUN):
                    continue
                for ch in reference["line"]:
                    if ch in missing or not is_fidelity_sensitive_char(ch) or ch in payload_text:
                        continue
                    if f"{reference['index']}:{ch}" in swap_keys:
                        continue
                    missing[ch] = reference

            if carried is None and len(removed) == 1 and len(inserted) == 1:
                chars = list(missing)
                if _is_deliberate_char_fix(removed[0], inserted[0], chars):
                    missing.clear()

            for ch, reference in missing.items():
                if ch in seen or len(hints) >= MAX_FIDELITY_HINTS:
                    continue
                seen.add(ch)
                substitute = _find_substitute(ch, reference, payload)
                if substitute is not None:
                    seen.add(f"swap:{reference['index']}:{ch}")
                    hints.append(
                        _swapped_char_hint(
                            {"oldChar": ch, "newChar": substitute["value"], "column": substitute["column"]},
                            live_anchor_for_payload(substitute["payloadIndex"]),
                            reference_anchor_for(reference),
                        )
                    )
                    continue
                hints.append(
                    _hidden_char_hint(ch, reference, live_anchor_for_reference(reference), reference_anchor_for(reference))
                )

            for candidate in swaps:
                if len(hints) >= MAX_FIDELITY_HINTS:
                    break
                key = f"swap:{candidate['reference']['index']}:{candidate['swapped']['oldChar']}"
                if key in seen:
                    continue
                seen.add(key)
                hints.append(
                    _swapped_char_hint(candidate["swapped"], candidate["liveAnchor"], reference_anchor_for(candidate["reference"]))
                )

            def indent_reference_for(payload_index: int, span=span, carried=carried, references=references, payload=payload, removed=removed):
                if not indent_hints_enabled:
                    return None
                if carried is not None:
                    nearest = None
                    nearest_distance = float("inf")
                    for candidate in references:
                        if (
                            candidate["index"] < span["start"] - INDENT_REFERENCE_WINDOW
                            or candidate["index"] > span["end"] + INDENT_REFERENCE_WINDOW
                        ):
                            continue
                        if _indent_mismatch_hint(payload[payload_index], candidate, None, None) is None:
                            continue
                        distance = abs(candidate["index"] - span["start"])
                        if distance < nearest_distance:
                            nearest = candidate
                            nearest_distance = distance
                    return nearest
                if len(removed) == len(payload):
                    return {"line": removed[payload_index], "index": span["start"] + payload_index}
                return None

            for index in range(len(payload)):
                if len(hints) >= MAX_FIDELITY_HINTS:
                    break
                payload_line = payload[index]
                reference = indent_reference_for(index)
                if reference is None:
                    continue
                indent_hint = _indent_mismatch_hint(
                    payload_line,
                    reference,
                    _at(result_hashes, result_index_for_payload(index)),
                    _at(original_hashes, reference["index"]),
                )
                if indent_hint is None:
                    continue
                key = f"indent:{reference['index']}:{payload_line}"
                if key in seen:
                    continue
                seen.add(key)
                hints.append(indent_hint)

            if separator_moved_enabled:
                separator_hint = _separator_moved_hint(
                    old_lines, span["start"], carried, payload, _at(original_hashes, span["start"])
                )
                if separator_hint is not None and len(hints) < MAX_FIDELITY_HINTS:
                    hints.append(separator_hint)

            if carried is None and len(removed) == len(inserted):
                for index in range(len(removed)):
                    if len(hints) >= MAX_FIDELITY_HINTS:
                        break
                    old_line = removed[index]
                    new_line = inserted[index]
                    if old_line == new_line or canon(old_line) != canon(new_line):
                        continue
                    key = f"trailing:{span['start'] + index}"
                    if key in seen:
                        continue
                    seen.add(key)
                    hints.append(_trailing_whitespace_hint(old_line, new_line, _at(original_hashes, span["start"] + index)))

        if removed and not inserted:
            lost = _separator_lost_hint(old_lines, span, original_hashes)
            if lost is not None and len(hints) < MAX_FIDELITY_HINTS:
                hints.append(lost)

        offset += span["replacementCount"] - removed_count

    return hints