"""Port of src/line-endings.ts."""

from __future__ import annotations


def count_newlines(content: str) -> int:
    return content.count("\n")


def split_separators(raw: str):
    separators = []
    index = 0
    while index < len(raw):
        char = raw[index]
        if char == "\r":
            if index + 1 < len(raw) and raw[index + 1] == "\n":
                separators.append("\r\n")
                index += 1
            else:
                separators.append("\r")
        elif char == "\n":
            separators.append("\n")
        index += 1
    return separators


def join_separators(content: str, separators) -> str:
    out = []
    separator_index = 0
    for index in range(len(content)):
        char = content[index]
        if char == "\n":
            separator = separators[separator_index] if separator_index < len(separators) else "\n"
            empty_line_before = index - 1 >= 0 and content[index - 1] == "\n"
            prev = separators[separator_index - 1] if separator_index - 1 >= 0 and separator_index - 1 < len(separators) else None
            follows_lone_cr = separator == "\n" and prev == "\r" and empty_line_before
            out.append("\r\n" if follows_lone_cr else separator)
            separator_index += 1
        else:
            out.append(char)
    return "".join(out)


def _source_line_map(base_line_count: int, spans):
    sorted_spans = sorted(spans, key=lambda s: s["start"])
    mapping = []
    base_line = 0
    for span in sorted_spans:
        while base_line < span["start"] and base_line < base_line_count:
            mapping.append(base_line)
            base_line += 1
        span_length = span["end"] - span["start"] + 1 if span["end"] >= span["start"] else 0
        for offset in range(span["replacementCount"]):
            if offset < span_length:
                mapping.append(span["start"] + offset)
            else:
                mapping.append(span["end"] if span_length > 0 else span["start"] - 1)
        base_line = span["end"] + 1 if span["end"] >= span["start"] else span["start"]
    while base_line < base_line_count:
        mapping.append(base_line)
        base_line += 1
    return mapping


def separators_for_spans(
    base_separators,
    base_line_count: int,
    spans,
    result_content: str,
    fallback: str,
    base_lines=None,
):
    consumed = set()
    if base_lines is not None and len(base_separators) < base_line_count:
        for span in spans:
            if span["replacementCount"] != 0 or span["end"] != base_line_count - 1:
                continue
            previous = base_lines[span["start"] - 1] if span["start"] - 1 >= 0 else None
            if previous is not None and previous.strip():
                consumed.add(span["start"] - 1)
    mapped = [
        base_separators[source]
        if 0 <= source < len(base_separators) and source not in consumed
        else ""
        for source in _source_line_map(base_line_count, spans)
    ]
    needed = count_newlines(result_content)
    result = []
    for index in range(needed):
        candidate = mapped[index] if index < len(mapped) else None
        if candidate is not None and candidate != "":
            result.append(candidate)
        else:
            result.append(result[index - 1] if index >= 1 else fallback)
    return result


def endings_for_range(separators, start_line: int, end_line: int):
    endings = []
    for line in range(start_line, end_line + 1):
        endings.append(separators[line - 1] if line - 1 < len(separators) else None)
    return endings


def split_with_endings(text: str):
    lines = []
    endings = []
    current = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\r":
            crlf = index + 1 < len(text) and text[index + 1] == "\n"
            endings.append("\r\n" if crlf else "\r")
            lines.append("".join(current))
            current = []
            if crlf:
                index += 1
            index += 1
            continue
        if char == "\n":
            endings.append("\n")
            lines.append("".join(current))
            current = []
            index += 1
            continue
        current.append(char)
        index += 1
    lines.append("".join(current))
    endings.append(None)
    return lines, endings


def apply_ending_overrides(separators, span_start: int, endings):
    if endings is None:
        return
    for index, ending in enumerate(endings):
        if ending is None:
            continue
        target = span_start + index
        if 0 <= target < len(separators):
            separators[target] = ending


def apply_span_endings(separators, spans):
    sorted_spans = sorted(spans, key=lambda s: s["start"])
    offset = 0
    for span in sorted_spans:
        endings = span.get("endings")
        if endings is not None:
            for index, ending in enumerate(endings):
                if ending is None:
                    continue
                target = span["start"] + offset + index
                if 0 <= target < len(separators):
                    separators[target] = ending
        offset += span["replacementCount"] - (span["end"] - span["start"] + 1)
