"""Port of core/tools/edit-diff.ts.

Line diffing uses difflib in place of the `diff` npm package; display-diff
formatting and patch generation mirror the jsdiff output shapes tau renders.
"""

from __future__ import annotations

import difflib
import os
import re
import unicodedata
from dataclasses import dataclass
from typing import Optional


def split_bom(content: str):
    return ("\ufeff", content[1:]) if content.startswith("\ufeff") else ("", content)


def normalize_to_lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


@dataclass
class TextReplacement:
    match_index: int
    match_length: int
    new_text: str


def _get_line_ending_at(content: str, offset: int) -> str:
    line_feed = content.find("\n", offset)
    if line_feed == -1:
        line_feed = content.rfind("\n", 0, offset + 1)
    if line_feed == -1:
        return "\r" if "\r" in content else "\n"
    return "\r\n" if content[line_feed - 1] == "\r" else "\n"


def apply_replacements_to_original(original_content: str, replacements) -> str:
    crlf_before = 0
    next_crlf = original_content.find("\r\n")

    def to_original(offset: int) -> int:
        nonlocal crlf_before, next_crlf
        while next_crlf != -1 and next_crlf - crlf_before < offset:
            crlf_before += 1
            next_crlf = original_content.find("\r\n", next_crlf + 2)
        return offset + crlf_before

    parts: list = []
    ends_with_cr = False

    def push(part: str):
        nonlocal ends_with_cr
        if len(part) == 0:
            return
        if ends_with_cr and part[0] == "\n":
            parts.append("\n")
        parts.append(part)
        ends_with_cr = part[-1] == "\r"

    position = 0
    for replacement in replacements:
        start = to_original(replacement.match_index)
        push(original_content[position:start])
        ending = _get_line_ending_at(original_content, start)
        push(replacement.new_text if ending == "\n" else replacement.new_text.replace("\n", ending))
        position = to_original(replacement.match_index + replacement.match_length)
    push(original_content[position:])
    return "".join(parts)


def normalize_for_fuzzy_match(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    text = re.sub(r"[\u2018\u2019\u201a\u201b]", "'", text)
    text = re.sub(r'[\u201c\u201d\u201e\u201f]', '"', text)
    text = re.sub(r"[\u2010\u2011\u2012\u2013\u2014\u2015\u2212]", "-", text)
    text = re.sub(r"[\u00a0\u2002-\u200a\u202f\u205f\u3000]", " ", text)
    return text


def _split_lines_with_endings(content: str) -> list:
    return re.findall(r"[^\n]*\n|[^\n]+", content)


def _get_line_spans(content: str) -> list:
    offset = 0
    spans = []
    for line in _split_lines_with_endings(content):
        spans.append({"start": offset, "end": offset + len(line)})
        offset += len(line)
    return spans


def _get_replacement_line_range(lines: list, replacement: TextReplacement):
    replacement_start = replacement.match_index
    replacement_end = replacement.match_index + replacement.match_length
    start_line = -1
    for i, line in enumerate(lines):
        if replacement_start >= line["start"] and replacement_start < line["end"]:
            start_line = i
            break
    if start_line == -1:
        raise ValueError("Replacement range is outside the base content.")
    end_line = start_line
    while end_line < len(lines) and lines[end_line]["end"] < replacement_end:
        end_line += 1
    if end_line >= len(lines):
        raise ValueError("Replacement range is outside the base content.")
    return {"startLine": start_line, "endLine": end_line + 1}


def _apply_replacements(content: str, replacements: list, offset: int = 0) -> str:
    result = content
    for replacement in reversed(replacements):
        match_index = replacement.match_index - offset
        result = result[:match_index] + replacement.new_text + result[match_index + replacement.match_length:]
    return result


def _widen_replacements_to_lines(original_content: str, base_content: str, replacements: list) -> list:
    original_lines = _get_line_spans(original_content)
    base_lines = _get_line_spans(base_content)
    if len(original_lines) != len(base_lines):
        raise ValueError("Cannot preserve unchanged lines because the base content has a different line count.")

    groups = []
    sorted_replacements = sorted(replacements, key=lambda r: r.match_index)
    for replacement in sorted_replacements:
        range_ = _get_replacement_line_range(base_lines, replacement)
        current = groups[-1] if groups else None
        if current and range_["startLine"] < current["endLine"]:
            current["endLine"] = max(current["endLine"], range_["endLine"])
            current["replacements"].append(replacement)
            continue
        groups.append({**range_, "replacements": [replacement]})

    result = []
    for group in groups:
        group_start_offset = base_lines[group["startLine"]]["start"]
        group_end_offset = base_lines[group["endLine"] - 1]["end"]
        original_start = original_lines[group["startLine"]]["start"]
        result.append(
            TextReplacement(
                match_index=original_start,
                match_length=original_lines[group["endLine"] - 1]["end"] - original_start,
                new_text=_apply_replacements(
                    base_content[group_start_offset:group_end_offset], group["replacements"], group_start_offset
                ),
            )
        )
    return result


def fuzzy_find_text(content: str, old_text: str) -> dict:
    exact_index = content.find(old_text)
    if exact_index != -1:
        return {
            "found": True,
            "index": exact_index,
            "matchLength": len(old_text),
            "usedFuzzyMatch": False,
            "contentForReplacement": content,
        }
    fuzzy_content = normalize_for_fuzzy_match(content)
    fuzzy_old_text = normalize_for_fuzzy_match(old_text)
    fuzzy_index = fuzzy_content.find(fuzzy_old_text)
    if fuzzy_index == -1:
        return {"found": False, "index": -1, "matchLength": 0, "usedFuzzyMatch": False, "contentForReplacement": content}
    return {
        "found": True,
        "index": fuzzy_index,
        "matchLength": len(fuzzy_old_text),
        "usedFuzzyMatch": True,
        "contentForReplacement": fuzzy_content,
    }


def _count_occurrences(content: str, old_text: str) -> int:
    fuzzy_content = normalize_for_fuzzy_match(content)
    fuzzy_old_text = normalize_for_fuzzy_match(old_text)
    return fuzzy_content.count(fuzzy_old_text)


def _get_not_found_error(path: str, edit_index: int, total_edits: int) -> ValueError:
    if total_edits == 1:
        return ValueError(
            f"Could not find the exact text in {path}. The old text must match exactly including all whitespace and newlines."
        )
    return ValueError(
        f"Could not find edits[{edit_index}] in {path}. The oldText must match exactly including all whitespace and newlines."
    )


def _get_duplicate_error(path: str, edit_index: int, total_edits: int, occurrences: int) -> ValueError:
    if total_edits == 1:
        return ValueError(
            f"Found {occurrences} occurrences of the text in {path}. The text must be unique. Please provide more context to make it unique."
        )
    return ValueError(
        f"Found {occurrences} occurrences of edits[{edit_index}] in {path}. Each oldText must be unique. Please provide more context to make it unique."
    )


def _get_empty_old_text_error(path: str, edit_index: int, total_edits: int) -> ValueError:
    if total_edits == 1:
        return ValueError(f"oldText must not be empty in {path}.")
    return ValueError(f"edits[{edit_index}].oldText must not be empty in {path}.")


def _get_no_change_error(path: str, total_edits: int) -> ValueError:
    if total_edits == 1:
        return ValueError(
            f"No changes made to {path}. The replacement produced identical content. This might indicate an issue with special characters or the text not existing as expected."
        )
    return ValueError(f"No changes made to {path}. The replacements produced identical content.")


def apply_edits_to_normalized_content(normalized_content: str, edits: list, path: str) -> dict:
    normalized_edits = [{"oldText": normalize_to_lf(e["oldText"]), "newText": normalize_to_lf(e["newText"])} for e in edits]

    for i, edit in enumerate(normalized_edits):
        if len(edit["oldText"]) == 0:
            raise _get_empty_old_text_error(path, i, len(normalized_edits))

    initial_matches = [fuzzy_find_text(normalized_content, e["oldText"]) for e in normalized_edits]
    used_fuzzy_match = any(m["usedFuzzyMatch"] for m in initial_matches)
    replacement_base_content = normalize_for_fuzzy_match(normalized_content) if used_fuzzy_match else normalized_content

    matched_edits = []
    for i, edit in enumerate(normalized_edits):
        match_result = fuzzy_find_text(replacement_base_content, edit["oldText"])
        if not match_result["found"]:
            raise _get_not_found_error(path, i, len(normalized_edits))
        occurrences = _count_occurrences(replacement_base_content, edit["oldText"])
        if occurrences > 1:
            raise _get_duplicate_error(path, i, len(normalized_edits), occurrences)
        matched_edits.append(
            {
                "editIndex": i,
                "matchIndex": match_result["index"],
                "matchLength": match_result["matchLength"],
                "newText": edit["newText"],
            }
        )

    matched_edits.sort(key=lambda m: m["matchIndex"])
    for i in range(1, len(matched_edits)):
        previous = matched_edits[i - 1]
        current = matched_edits[i]
        if previous["matchIndex"] + previous["matchLength"] > current["matchIndex"]:
            raise ValueError(
                f"edits[{previous['editIndex']}] and edits[{current['editIndex']}] overlap in {path}. "
                f"Merge them into one edit or target disjoint regions."
            )

    base_content = normalized_content
    replacements = (
        _widen_replacements_to_lines(normalized_content, replacement_base_content, matched_edits)
        if used_fuzzy_match
        else [TextReplacement(m["matchIndex"], m["matchLength"], m["newText"]) for m in matched_edits]
    )
    new_content = _apply_replacements(base_content, replacements)

    if base_content == new_content:
        raise _get_no_change_error(path, len(normalized_edits))

    return {"baseContent": base_content, "newContent": new_content, "replacements": replacements}


# ---------------------------------------------------------------- jsdiff stand-ins


def _split_keep_ends(text: str) -> list:
    """Split into lines preserving trailing newlines (jsdiff diffLines behavior)."""
    if not text:
        return []
    lines = text.split("\n")
    result = [line + "\n" for line in lines[:-1]]
    if lines[-1]:
        result.append(lines[-1])
    return result


def _count_lines(text: str) -> int:
    return text.count("\n") + 1


def _count_line_feeds(text: str, start: int, end: int) -> int:
    return text.count("\n", start, end)


def _diff_lines(old_text: str, new_text: str) -> list:
    """jsdiff diffLines() shape: [{value, added?, removed?, count}]."""
    old_lines = _split_keep_ends(old_text)
    new_lines = _split_keep_ends(new_text)
    matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
    parts = []
    for opcode, i1, i2, j1, j2 in matcher.get_opcodes():
        if opcode == "equal":
            parts.append({"value": "".join(old_lines[i1:i2]), "count": i2 - i1})
        else:
            if opcode in ("replace", "delete"):
                parts.append({"value": "".join(old_lines[i1:i2]), "removed": True, "count": i2 - i1})
            if opcode in ("replace", "insert"):
                parts.append({"value": "".join(new_lines[j1:j2]), "added": True, "count": j2 - j1})
    return parts


def _format_display_diff(parts, old_start_line: int, new_start_line: int, line_num_width: int, context_lines: int):
    output = []
    old_line_num = old_start_line
    new_line_num = new_start_line
    last_was_change = False
    first_changed_line = None

    for i, part in enumerate(parts):
        raw = part["value"].split("\n")
        if raw and raw[-1] == "":
            raw.pop()
        if part.get("added") or part.get("removed"):
            if first_changed_line is None:
                first_changed_line = new_line_num
            for line in raw:
                if part.get("added"):
                    output.append(f"+{str(new_line_num).rjust(line_num_width)} {line}")
                    new_line_num += 1
                else:
                    output.append(f"-{str(old_line_num).rjust(line_num_width)} {line}")
                    old_line_num += 1
            last_was_change = True
        else:
            next_part_is_change = i < len(parts) - 1 and (parts[i + 1].get("added") or parts[i + 1].get("removed"))
            has_leading_change = last_was_change
            has_trailing_change = next_part_is_change

            def pad_blank():
                return f" {''.rjust(line_num_width)} ..."

            if has_leading_change and has_trailing_change:
                if len(raw) <= context_lines * 2:
                    for line in raw:
                        output.append(f" {str(old_line_num).rjust(line_num_width)} {line}")
                        old_line_num += 1
                        new_line_num += 1
                else:
                    leading = raw[:context_lines]
                    trailing = raw[len(raw) - context_lines:]
                    skipped = len(raw) - len(leading) - len(trailing)
                    for line in leading:
                        output.append(f" {str(old_line_num).rjust(line_num_width)} {line}")
                        old_line_num += 1
                        new_line_num += 1
                    output.append(pad_blank())
                    old_line_num += skipped
                    new_line_num += skipped
                    for line in trailing:
                        output.append(f" {str(old_line_num).rjust(line_num_width)} {line}")
                        old_line_num += 1
                        new_line_num += 1
            elif has_leading_change:
                shown = raw[:context_lines]
                skipped = len(raw) - len(shown)
                for line in shown:
                    output.append(f" {str(old_line_num).rjust(line_num_width)} {line}")
                    old_line_num += 1
                    new_line_num += 1
                if skipped > 0:
                    output.append(pad_blank())
                    old_line_num += skipped
                    new_line_num += skipped
            elif has_trailing_change:
                skipped = max(0, len(raw) - context_lines)
                if skipped > 0:
                    output.append(pad_blank())
                    old_line_num += skipped
                    new_line_num += skipped
                for line in raw[skipped:]:
                    output.append(f" {str(old_line_num).rjust(line_num_width)} {line}")
                    old_line_num += 1
                    new_line_num += 1
            else:
                old_line_num += len(raw)
                new_line_num += len(raw)
            last_was_change = False

    return {"output": output, "firstChangedLine": first_changed_line}


def generate_diff_string(old_content: str, new_content: str, context_lines: int = 4):
    line_num_width = len(str(max(_count_lines(old_content), _count_lines(new_content))))
    shown = _format_display_diff(_diff_lines(old_content, new_content), 1, 1, line_num_width, context_lines)
    return {"diff": "\n".join(shown["output"]), "firstChangedLine": shown["firstChangedLine"]}


# ---------------------------------------------------------------- unified patch (jsdiff createTwoFilesPatch shape)


def _new_cursor_at(opcodes, s: int) -> int:
    """0-based new-file line index corresponding to old-file line `s`."""
    cursor = 0
    for opcode, i1, i2, j1, j2 in opcodes:
        if opcode == "equal":
            if i2 <= s:
                cursor = j2
            else:
                cursor = j1 + max(0, min(s, i2) - i1)
                break
        elif opcode in ("replace", "delete"):
            if i2 <= s:
                cursor = j2
            else:
                break
        else:  # insert
            if i1 <= s:
                cursor = j2
            else:
                break
    return cursor


def _hunks(old_text: str, new_text: str, context_lines: int = 4) -> list:
    """Unified-diff hunks as (old_start, new_start, [prefixed lines]), jsdiff format."""
    old_lines = _split_keep_ends(old_text)
    new_lines = _split_keep_ends(new_text)
    opcodes = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False).get_opcodes()

    # Change ranges in old coordinates, extended by context, merged when they touch.
    ranges = []
    for opcode, i1, i2, j1, j2 in opcodes:
        if opcode == "equal":
            continue
        start = max(0, i1 - context_lines)
        end = min(len(old_lines), i2 + context_lines)
        ranges.append([start, end])
    merged = []
    for r in ranges:
        if merged and r[0] <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], r[1])
        else:
            merged.append(r)

    result = []
    for s, e in merged:
        new_cursor = _new_cursor_at(opcodes, s)
        hunk_lines = []
        new_count = 0
        for opcode, i1, i2, j1, j2 in opcodes:
            if opcode == "equal":
                a, b = max(i1, s), min(i2, e)
                if b > a:
                    for l in old_lines[a:b]:
                        hunk_lines.append(" " + l.rstrip("\n"))
                    new_count += b - a
            elif opcode in ("replace", "delete"):
                if i1 >= e or i2 <= s:
                    continue
                seg = old_lines[max(i1, s):min(i2, e)]
                for l in seg:
                    hunk_lines.append("-" + l.rstrip("\n"))
                for l in new_lines[j1:j2]:
                    hunk_lines.append("+" + l.rstrip("\n"))
                new_count += j2 - j1
            else:  # insert
                if not (s <= i1 <= e):
                    continue
                for l in new_lines[j1:j2]:
                    hunk_lines.append("+" + l.rstrip("\n"))
                new_count += j2 - j1
        old_count = e - s
        old_header = f"-{s + 1}" + (f",{old_count}" if old_count != 1 else "")
        new_header = f"+{new_cursor + 1}" + (f",{new_count}" if new_count != 1 else "")
        result.append((s + 1, new_cursor + 1, [f"@@ {old_header} {new_header} @@"] + hunk_lines))
    return result


def generate_unified_patch(path: str, old_content: str, new_content: str, context_lines: int = 4) -> str:
    hunks = _hunks(old_content, new_content, context_lines)
    if not hunks:
        return ""
    parts = ["--- " + path, "+++ " + path]
    for _, _, lines in hunks:
        parts.extend(lines)
    return "\n".join(parts) + "\n"


def _line_start_before(text: str, offset: int) -> int:
    return 0 if offset == 0 else text.rfind("\n", 0, offset) + 1


DIFF_WINDOW_MARGIN_LINES = 32


def _get_diff_windows(base_content: str, replacements: list) -> list:
    windows = []
    offset_delta = 0
    line_delta = 0
    cursor_offset = 0
    cursor_line = 0
    for replacement in replacements:
        match_end = replacement.match_index + replacement.match_length
        start = _line_start_before(base_content, replacement.match_index)
        for _ in range(DIFF_WINDOW_MARGIN_LINES):
            if start <= 0:
                break
            start = _line_start_before(base_content, start - 1)
        end = match_end
        i = 0
        while i <= DIFF_WINDOW_MARGIN_LINES and end < len(base_content):
            search_from = max(match_end - 1, replacement.match_index) if i == 0 else end
            line_feed = base_content.find("\n", search_from)
            end = len(base_content) if line_feed == -1 else line_feed + 1
            i += 1
        replacement_offset_delta = len(replacement.new_text) - replacement.match_length
        replacement_line_delta = (
            _count_line_feeds(replacement.new_text, 0, len(replacement.new_text))
            - _count_line_feeds(base_content, replacement.match_index, match_end)
        )
        previous = windows[-1] if windows else None
        if previous and start <= previous["oldEnd"]:
            previous["oldEnd"] = max(previous["oldEnd"], end)
            previous["newEnd"] = previous["oldEnd"] + offset_delta + replacement_offset_delta
        else:
            cursor_line += _count_line_feeds(base_content, cursor_offset, start)
            cursor_offset = start
            windows.append(
                {
                    "oldStart": start,
                    "oldEnd": end,
                    "oldLine": cursor_line,
                    "newStart": start + offset_delta,
                    "newEnd": end + offset_delta + replacement_offset_delta,
                    "newLine": cursor_line + line_delta,
                }
            )
        offset_delta += replacement_offset_delta
        line_delta += replacement_line_delta
    return windows


def generate_edit_diff(path: str, base_content: str, new_content: str, replacements: list, context_lines: int = 4) -> dict:
    line_num_width = len(str(max(_count_lines(base_content), _count_lines(new_content))))
    skip_marker = f" {''.rjust(line_num_width)} ..."
    output: list = []
    patch_parts = ["--- " + path, "+++ " + path]
    first_changed_line = None
    for window in _get_diff_windows(base_content, replacements):
        old_text = base_content[window["oldStart"]:window["oldEnd"]]
        new_text = new_content[window["newStart"]:window["newEnd"]]
        shown = _format_display_diff(
            _diff_lines(old_text, new_text), window["oldLine"] + 1, window["newLine"] + 1, line_num_width, context_lines
        )
        if first_changed_line is None:
            first_changed_line = shown["firstChangedLine"]
        if output and output[-1] == skip_marker and shown["output"] and shown["output"][0] == skip_marker:
            shown["output"] = shown["output"][1:]
        output.extend(shown["output"])
        for _, _, lines in _hunks(old_text, new_text, context_lines):
            patch_parts.extend(lines)
    return {"diff": "\n".join(output), "patch": "\n".join(patch_parts) + "\n", "firstChangedLine": first_changed_line}
