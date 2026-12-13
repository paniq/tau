"""Port of src/replace-diff.ts — anchored diff generation.

The node build uses the npm ``diff`` package; this port uses difflib for the array/line
diffs and ports the span-based anchored renderer (gen_span_diff) faithfully, which is the
path a replace edit takes (spans are known from the edit's anchors).
"""

from __future__ import annotations

import difflib
import re
from typing import Optional

from .hashline.alphabet import HASH_CLASS
from .hashline.hash import ANCHOR_LEN, HASH_SEP, _line_hashes_pure
from .hashline.apply import changed_range
from .constants import MAX_DIFF_INPUT_BYTES
from .utils import is_blank_line, split_lines

try:
    from tau.coding_agent.tools.truncate import format_size, DEFAULT_MAX_BYTES
except Exception:  # pragma: no cover - fall back if tau internals unavailable
    DEFAULT_MAX_BYTES = 50 * 1024

    def format_size(size: int) -> str:
        if size < 1024:
            return f"{size}B"
        if size < 1024 * 1024:
            return f"{size / 1024:.1f}KB"
        return f"{size / (1024 * 1024):.1f}MB"

ANCHORED_DIFF_ROW_RE = re.compile(rf"^([+ -])({HASH_CLASS})│")
_ELLIPSIS = object()


def _byte_len(text: str) -> int:
    return len(text.encode("utf-8"))


def fmt_diff_line(prefix: str, line: str, hash_value) -> str:
    return f"{prefix}{hash_value if hash_value else ' ' * ANCHOR_LEN}{HASH_SEP}{line}"


def _diff_arrays(old, new):
    """difflib opcodes shaped like diffArrays parts: {count, added, removed}."""
    sm = difflib.SequenceMatcher(a=old, b=new, autojunk=False)
    parts = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            parts.append({"count": i2 - i1, "added": False, "removed": False})
        elif tag == "delete":
            parts.append({"count": i2 - i1, "added": False, "removed": True})
        elif tag == "insert":
            parts.append({"count": j2 - j1, "added": True, "removed": False})
        else:
            parts.append({"count": min(i2 - i1, j2 - j1), "added": True, "removed": True})
            # remainder handled as equal-ish; good enough for span computation
            if (i2 - i1) > (j2 - j1):
                parts.append({"count": (i2 - i1) - (j2 - j1), "added": False, "removed": True})
            elif (j2 - j1) > (i2 - i1):
                parts.append({"count": (j2 - j1) - (i2 - i1), "added": True, "removed": False})
    return parts


def spans_from_hashes(old_hashes, new_hashes):
    spans = []
    old_idx = 0
    i = 0
    parts = _diff_arrays(old_hashes, new_hashes)
    while i < len(parts):
        part = parts[i]
        if not part["added"] and not part["removed"]:
            old_idx += part["count"]
            i += 1
            continue
        run_start = old_idx
        removed_total = 0
        added_total = 0
        while i < len(parts):
            run = parts[i]
            if not run["added"] and not run["removed"]:
                break
            count = run["count"]
            if run["removed"] and not run["added"]:
                removed_total += count
                old_idx += count
            elif run["added"] and not run["removed"]:
                added_total += count
            else:
                removed_total += count
                added_total += count
                old_idx += count
            i += 1
        spans.append({"start": run_start, "end": run_start + removed_total - 1, "replacementCount": added_total})
    return spans


def disambiguate_duplicate_anchors(diff: str) -> str:
    if "│" not in diff:
        return diff
    live = set()
    lines = diff.split("\n")
    for line in lines:
        match = ANCHORED_DIFF_ROW_RE.match(line)
        if not match:
            continue
        if match.group(1) in ("+", " "):
            live.add(match.group(2))
    if not live:
        return diff
    changed = False
    out = []
    for line in lines:
        match = ANCHORED_DIFF_ROW_RE.match(line)
        if not match or match.group(1) != "-":
            out.append(line)
            continue
        if match.group(2) not in live:
            out.append(line)
            continue
        changed = True
        out.append(f"-{' ' * ANCHOR_LEN}│{line[match.end():]}")
    return "\n".join(out) if changed else diff


def _place_spans(old_len: int, new_len: int, spans):
    sorted_spans = sorted(spans, key=lambda s: (s["start"], s["end"]))
    for span in sorted_spans:
        if span["start"] > span["end"]:
            if span["end"] != span["start"] - 1 or span["start"] < 0 or span["start"] > old_len:
                return None
        else:
            if span["start"] < 0 or span["end"] >= old_len:
                return None
    for i in range(1, len(sorted_spans)):
        if sorted_spans[i]["start"] <= sorted_spans[i - 1]["end"]:
            return None
    placed = []
    offset = 0
    removed_sum = 0
    added_sum = 0
    for span in sorted_spans:
        span_len = max(0, span["end"] - span["start"] + 1)
        new_start = span["start"] + offset
        new_end = new_start + span["replacementCount"] - 1
        if new_start < 0 or new_start > new_len:
            return None
        if span["replacementCount"] == 0:
            if new_end != new_start - 1:
                return None
        elif new_end >= new_len:
            return None
        placed.append({"oldStart": span["start"], "oldEnd": span["end"], "newStart": new_start, "newEnd": new_end})
        offset += span["replacementCount"] - span_len
        removed_sum += span_len
        added_sum += span["replacementCount"]
    if old_len - removed_sum + added_sum != new_len:
        return None
    return placed


def _trim_placed_spans(placed, old_lines, new_lines, old_hashes, new_hashes):
    new_index_by_hash = {}
    for index, h in enumerate(new_hashes):
        new_index_by_hash.setdefault(h, index)
    out = []
    for span in placed:
        if span["oldStart"] > span["oldEnd"] or span["newStart"] > span["newEnd"]:
            out.append(span)
            continue
        pairs = []
        last_new = span["newStart"] - 1
        for old_idx in range(span["oldStart"], span["oldEnd"] + 1):
            new_idx = new_index_by_hash.get(old_hashes[old_idx])
            if new_idx is None or new_idx < span["newStart"] or new_idx > span["newEnd"] or new_idx <= last_new:
                continue
            if old_lines[old_idx] != new_lines[new_idx]:
                continue
            pairs.append((old_idx, new_idx))
            last_new = new_idx
        if not pairs:
            out.append(span)
            continue
        old_cursor = span["oldStart"]
        new_cursor = span["newStart"]
        for old_idx, new_idx in pairs:
            if old_cursor <= old_idx - 1 or new_cursor <= new_idx - 1:
                out.append({"oldStart": old_cursor, "oldEnd": old_idx - 1, "newStart": new_cursor, "newEnd": new_idx - 1})
            old_cursor = old_idx + 1
            new_cursor = new_idx + 1
        if old_cursor <= span["oldEnd"] or new_cursor <= span["newEnd"]:
            out.append({"oldStart": old_cursor, "oldEnd": span["oldEnd"], "newStart": new_cursor, "newEnd": span["newEnd"]})
    return out


class _RowEmitter:
    def __init__(self, max_line_bytes: float, max_bytes: float):
        self.output = []
        self.line_numbers = []
        self.max_line_bytes = max_line_bytes
        self.max_bytes = max_bytes
        self.out_bytes = 0
        self.stopped = False
        self.truncated = False

    def emit_plain(self, line: str, num=None):
        if self.stopped:
            return
        line_bytes = _byte_len(line) + 1
        if self.out_bytes + line_bytes > self.max_bytes:
            self.stopped = True
            self.truncated = True
            return
        self.out_bytes += line_bytes
        self.output.append(line)
        self.line_numbers.append(num)

    def emit_row(self, prefix: str, line: str, hash_value, num=None):
        if self.stopped:
            return
        full = fmt_diff_line(prefix, line, hash_value)
        row_bytes = _byte_len(full)
        if row_bytes > self.max_line_bytes:
            marker = f"[Row is {format_size(row_bytes)}, exceeds {format_size(self.max_line_bytes)}; content not shown. Use read to see the full line.]"
            self.emit_plain(fmt_diff_line(prefix, marker, hash_value), num)
            return
        if self.out_bytes + row_bytes + 1 > self.max_bytes:
            self.stopped = True
            self.truncated = True
            return
        self.out_bytes += row_bytes + 1
        self.output.append(full)
        self.line_numbers.append(num)


def gen_span_diff(old_content, new_content, context_lines, new_hashes, old_hashes, max_line_bytes, max_bytes, spans):
    old_lines = split_lines(old_content)
    new_lines = split_lines(new_content)
    if len(old_hashes) != len(old_lines) or len(new_hashes) != len(new_lines):
        return None
    placed = _place_spans(len(old_lines), len(new_lines), spans)
    if not placed:
        return None
    trimmed = _trim_placed_spans(placed, old_lines, new_lines, old_hashes, new_hashes)
    ordered = sorted(trimmed, key=lambda s: (s["oldStart"], s["newStart"]))
    old_pos = 0
    new_pos = 0
    for span in ordered:
        if span["oldStart"] < old_pos or span["newStart"] < new_pos:
            return None
        gap_old = span["oldStart"] - old_pos
        gap_new = span["newStart"] - new_pos
        if gap_old != gap_new or gap_old < 0:
            return None
        old_pos = span["oldEnd"] + 1
        new_pos = span["newEnd"] + 1
    removed_total = sum(max(0, s["oldEnd"] - s["oldStart"] + 1) for s in ordered)
    added_total = sum(max(0, s["newEnd"] - s["newStart"] + 1) for s in ordered)
    if len(old_lines) - removed_total + added_total != len(new_lines):
        return None

    em = _RowEmitter(max_line_bytes, max_bytes)
    first_changed_line = None

    def emit_gap(gap_start_new, gap_len, position):
        if em.stopped or gap_len <= 0:
            return
        if position == "leading":
            count = context_lines
            if context_lines > 0 and gap_len > count and is_blank_line(new_lines[gap_start_new + gap_len - 1]):
                count += 1
            count = min(count, gap_len)
            skip_start = gap_len - count
            if skip_start > 0:
                em.emit_plain(" ...", None)
            for k in range(gap_len - count, gap_len):
                if em.stopped:
                    break
                new_idx = gap_start_new + k
                em.emit_row(" ", new_lines[new_idx], new_hashes[new_idx], new_idx + 1)
            return
        if position == "trailing":
            count = context_lines
            if context_lines > 0 and gap_len > count and is_blank_line(new_lines[gap_start_new]):
                count += 1
            count = min(count, gap_len)
            for k in range(count):
                if em.stopped:
                    break
                new_idx = gap_start_new + k
                em.emit_row(" ", new_lines[new_idx], new_hashes[new_idx], new_idx + 1)
            if gap_len > count:
                em.emit_plain(" ...", None)
            return
        head_count = context_lines
        tail_count = context_lines
        if context_lines > 0 and gap_len - head_count > tail_count and is_blank_line(new_lines[gap_start_new + head_count - 1]):
            head_count += 1
        if context_lines > 0 and gap_len - tail_count > head_count and is_blank_line(new_lines[gap_start_new + gap_len - tail_count]):
            tail_count += 1
        middle_len = gap_len - head_count - tail_count
        if middle_len <= 0:
            for k in range(gap_len):
                if em.stopped:
                    break
                new_idx = gap_start_new + k
                em.emit_row(" ", new_lines[new_idx], new_hashes[new_idx], new_idx + 1)
            return
        for k in range(head_count):
            if em.stopped:
                break
            new_idx = gap_start_new + k
            em.emit_row(" ", new_lines[new_idx], new_hashes[new_idx], new_idx + 1)
        if not em.stopped:
            em.emit_plain(" ...", None)
        for k in range(gap_len - tail_count, gap_len):
            if em.stopped:
                break
            new_idx = gap_start_new + k
            em.emit_row(" ", new_lines[new_idx], new_hashes[new_idx], new_idx + 1)

    old_pos = 0
    new_pos = 0
    for span_idx, span in enumerate(ordered):
        if em.stopped:
            break
        gap_len = span["oldStart"] - old_pos
        emit_gap(new_pos, gap_len, "leading" if span_idx == 0 else "middle")
        if em.stopped:
            break
        if first_changed_line is None:
            first_changed_line = span["newStart"] + 1
        for old_idx in range(span["oldStart"], span["oldEnd"] + 1):
            if em.stopped:
                break
            em.emit_row("-", old_lines[old_idx], old_hashes[old_idx], old_idx + 1)
        for new_idx in range(span["newStart"], span["newEnd"] + 1):
            if em.stopped:
                break
            em.emit_row("+", new_lines[new_idx], new_hashes[new_idx], new_idx + 1)
        old_pos = span["oldEnd"] + 1
        new_pos = span["newEnd"] + 1
    if not em.stopped:
        emit_gap(new_pos, len(old_lines) - old_pos, "trailing")
    if em.truncated:
        em.output.append(" ...")
        em.line_numbers.append(None)
        em.output.append(f"[diff truncated at {format_size(max_bytes)}; use read to see the rest.]")
        em.line_numbers.append(None)
    return {"diff": "\n".join(em.output), "firstChangedLine": first_changed_line, "lineNumbers": em.line_numbers}


def _over_diff_input_limit(old_content, new_content) -> bool:
    return _byte_len(old_content) + _byte_len(new_content) > MAX_DIFF_INPUT_BYTES


def gen_diff(old_content, new_content, context_lines=2, new_content_hashes=None, old_content_hashes=None, limits=None, spans=None):
    unlimited = bool(limits and limits.get("unlimited"))
    max_line_bytes = float("inf") if unlimited else (limits or {}).get("maxLineBytes", DEFAULT_MAX_BYTES)
    max_bytes = float("inf") if unlimited else (limits or {}).get("maxBytes", DEFAULT_MAX_BYTES)

    if spans and new_content_hashes and old_content_hashes:
        anchored = gen_span_diff(old_content, new_content, context_lines, new_content_hashes, old_content_hashes, max_line_bytes, max_bytes, spans)
        if anchored:
            anchored["diff"] = disambiguate_duplicate_anchors(anchored["diff"])
            return anchored

    # General fallback: difflib line diff with anchored rows and context collapsing.
    effective_new_hashes = new_content_hashes if new_content_hashes is not None else _line_hashes_pure(new_content)
    old_lines = split_lines(old_content)
    new_lines = split_lines(new_content)
    sm = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
    em = _RowEmitter(max_line_bytes, max_bytes)
    first_changed_line = None
    opcodes = sm.get_opcodes()

    def emit_context(start, end):
        # start/end are 0-based new-line indices of an unchanged run.
        length = end - start
        if length <= context_lines * 2:
            for idx in range(start, end):
                if em.stopped:
                    break
                em.emit_row(" ", new_lines[idx], effective_new_hashes[idx], idx + 1)
            return
        # A blank line at either boundary counts as one extra context line, so a big
        # gap does not collapse straight through an empty line (genSpanDiff's rule).
        head_count = context_lines
        tail_count = context_lines
        if context_lines > 0 and length - head_count > tail_count and is_blank_line(new_lines[start + head_count - 1]):
            head_count += 1
        if context_lines > 0 and length - tail_count > head_count and is_blank_line(new_lines[end - tail_count]):
            tail_count += 1
        for idx in range(start, start + head_count):
            if em.stopped:
                break
            em.emit_row(" ", new_lines[idx], effective_new_hashes[idx], idx + 1)
        em.emit_plain(" ...", None)
        for idx in range(end - tail_count, end):
            if em.stopped:
                break
            em.emit_row(" ", new_lines[idx], effective_new_hashes[idx], idx + 1)

    prev_changed = False
    for tag, i1, i2, j1, j2 in opcodes:
        if em.stopped:
            break
        if tag == "equal":
            if prev_changed or (j2 - j1) > context_lines * 2:
                emit_context(j1, j2)
            else:
                for idx in range(j1, j2):
                    if em.stopped:
                        break
                    em.emit_row(" ", new_lines[idx], effective_new_hashes[idx], idx + 1)
            prev_changed = False
        else:
            if first_changed_line is None:
                first_changed_line = j1 + 1
            for idx in range(i1, i2):
                if em.stopped:
                    break
                em.emit_row("-", old_lines[idx], old_content_hashes[idx] if old_content_hashes else None, idx + 1)
            for idx in range(j1, j2):
                if em.stopped:
                    break
                em.emit_row("+", new_lines[idx], effective_new_hashes[idx], idx + 1)
            prev_changed = True
    if em.truncated:
        em.output.append(" ...")
        em.line_numbers.append(None)
        em.output.append(f"[diff truncated at {format_size(max_bytes)}; use read to see the rest.]")
        em.line_numbers.append(None)
    diff = "\n".join(em.output)
    if new_content_hashes and old_content_hashes:
        diff = disambiguate_duplicate_anchors(diff)
    return {"diff": diff, "firstChangedLine": first_changed_line, "lineNumbers": em.line_numbers}


def gen_patch(path: str, old_content: str, new_content: str, limits=None):
    import difflib as _dl

    unlimited = bool(limits and limits.get("unlimited"))
    if not unlimited and _over_diff_input_limit(old_content, new_content):
        return {"patch": "", "truncated": True}
    full = "\n".join(
        _dl.unified_diff(
            old_content.split("\n"),
            new_content.split("\n"),
            fromfile=path,
            tofile=path,
            lineterm="",
            n=4,
        )
    )
    return {"patch": full, "truncated": False}
