"""Port of src/match-isolation.ts — detect matches embedded in larger identifiers.

A replace_match occurrence whose edge touches an identifier character (letters, digits,
"_", "$", and other Unicode ID_Continue, excluding CJK scripts which count as prose) is
refused unless allowEmbeddedMatch is set, so replacing every occurrence cannot rewrite
text outside the intended fragment.
"""

from __future__ import annotations

MAX_ISOLATION_ROWS = 3


def _is_cjk(char: str) -> bool:
    cp = ord(char)
    return (
        0x4E00 <= cp <= 0x9FFF
        or 0x3400 <= cp <= 0x4DBF
        or 0x3040 <= cp <= 0x309F
        or 0x30A0 <= cp <= 0x30FF
        or 0x1100 <= cp <= 0x11FF
        or 0xAC00 <= cp <= 0xD7AF
        or 0xF900 <= cp <= 0xFAFF
        or 0x20000 <= cp <= 0x2A6DF
    )


def is_identifier_char(code_point) -> bool:
    if code_point is None:
        return False
    if code_point == 0x24:  # "$"
        return True
    char = chr(code_point)
    if _is_cjk(char):
        return False
    return char.isalnum() or char == "_" or ("a" + char).isidentifier()


def _code_point_before(text: str, index: int):
    if index <= 0:
        return None
    return ord(text[index - 1])


def _identifier_start(line: str, index: int) -> int:
    start = index
    while True:
        previous = _code_point_before(line, start)
        if not is_identifier_char(previous):
            return start
        start -= 1


def _identifier_end(line: str, index: int) -> int:
    end = index
    while True:
        nxt = ord(line[end]) if end < len(line) else None
        if not is_identifier_char(nxt):
            return end
        end += 1


def _code_point_column(line: str, index: int) -> int:
    return len(line[:index]) + 1


def _violation_at(line: str, found: int, match_text: str):
    end = found + len(match_text)
    left_glued = is_identifier_char(_code_point_before(line, found)) and is_identifier_char(ord(match_text[0]))
    right_glued = is_identifier_char(ord(line[end]) if end < len(line) else None) and is_identifier_char(ord(match_text[-1]))
    if not left_glued and not right_glued:
        return None
    side = "both" if (left_glued and right_glued) else ("before" if left_glued else "after")
    identifier = line[_identifier_start(line, found) : _identifier_end(line, end)]
    return {"side": side, "identifier": identifier}


def scan_match_range(lines, anchors, match_text: str, first_line: int):
    if not match_text:
        return {"occurrences": 0, "violations": []}
    occurrences = 0
    violations = []
    for offset, line in enumerate(lines):
        cursor = 0
        while True:
            found = line.find(match_text, cursor)
            if found < 0:
                break
            cursor = found + len(match_text)
            occurrences += 1
            violation = _violation_at(line, found, match_text)
            if violation is None:
                continue
            violations.append(
                {
                    "line": first_line + offset,
                    "column": _code_point_column(line, found),
                    "side": violation["side"],
                    "identifier": violation["identifier"],
                    "lineText": line,
                    "anchor": anchors[offset],
                }
            )
    return {"occurrences": occurrences, "violations": violations}


def _quote_text(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def _side_phrase(side: str) -> str:
    if side == "both":
        return "both of its edges touch identifier characters"
    return "its left edge touches an identifier character" if side == "before" else "its right edge touches an identifier character"


def not_isolated_message(match_text: str, display_path: str, start_line: int, end_line: int, scan) -> str:
    from .hashline.resolve import fmt_region

    violations = scan["violations"]
    first = violations[0]
    seen = set()
    offending = []
    for violation in violations:
        if violation["line"] in seen:
            continue
        seen.add(violation["line"])
        offending.append(violation)
    shown = offending[:MAX_ISOLATION_ROWS]
    rows = fmt_region([v["anchor"] for v in shown], [v["lineText"] for v in shown])
    hidden = len(offending) - len(shown)
    more = (
        f"\n[{_plural(hidden, 'more offending row')}; narrow replace_from/replace_to to inspect {'it' if hidden == 1 else 'them'}]"
        if hidden > 0
        else ""
    )
    range_label = f"line {start_line}" if start_line == end_line else f"lines {start_line}-{end_line}"
    count = (
        f"all {_plural(scan['occurrences'], 'occurrence')}"
        if len(violations) == scan["occurrences"]
        else f"{len(violations)} of the {_plural(scan['occurrences'], 'occurrence')}"
    )
    header = (
        f'[E_MATCH_NOT_ISOLATED] "match" {_quote_text(match_text)} is embedded in a larger identifier in '
        f"{range_label} of {display_path}: {count} touch an identifier character, so replacing every occurrence "
        "would rewrite text outside the fragment. Nothing was written."
    )
    located = (
        f"First at line {first['line']}, col {first['column']}: the occurrence sits inside "
        f"{_quote_text(first['identifier'])}, and {_side_phrase(first['side'])}."
    )
    row_count = "Rows" if len(shown) == len(offending) else f"Rows (first {len(shown)} of {len(offending)})"
    advice = (
        "Fix: narrow replace_from/replace_to to the rows that should change, put the whole identifier in \"match\" "
        f"(the first is {_quote_text(first['identifier'])}), or pass \"allowEmbeddedMatch\": true to replace inside "
        "a larger identifier on purpose."
    )
    return f"{header}\n\n{located}\n{row_count}:\n\n{rows}{more}\n\n{advice}"
