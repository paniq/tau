"""Port of src/replace-render.ts — TUI render functions for the hashline tools.

These are consulted by tau's TUI (via the extension host) instead of the node build's
component system: render functions return plain styled strings / lines of strings using
tau's theme. The edit tools show an anchored, colored diff; the call line shows the tool
name plus the path or anchor range.
"""

from __future__ import annotations

import re

from .utils import numbered_read, with_line_numbers
_GUTTER_RE = re.compile(r"^\s*\d+\s+│\s*")
RESULT_PREVIEW_LINES = 16


def _get_field(obj, name, default=None):
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _result_text(result) -> str:
    content = _get_field(result, "content") or []
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    texts = []
    for block in content:
        btype = block.get("type") if isinstance(block, dict) else getattr(block, "type", None)
        if btype == "text":
            text = block.get("text") if isinstance(block, dict) else getattr(block, "text", "")
            if text:
                texts.append(text)
    return "\n".join(texts)

_BATCH_HEADER_RE = re.compile(r"^batch \d+:\n")


_SUMMARY_CUTS = ("\n\nDiff (", "\n\nWarnings:\n", "\n\nHints:\n")


def _extract_summary(text):
    """The model-facing summary lines: the head of the text, before the echoed diff or notices."""
    if not text:
        return None
    cut = len(text)
    for marker in _SUMMARY_CUTS:
        index = text.find(marker)
        if 0 <= index < cut:
            cut = index
    summary = text[:cut]
    # A batch result's leading "[batch N: ...]" is already drawn from the diff header.
    if re.match(r"^\[batch \d+:.*\]$", summary.split("\n", 1)[0]):
        return None
    return summary if summary else None


def _extract_hints(text):
    marker = "\n\nHints:\n"
    index = text.find(marker)
    if index < 0:
        return None
    return [line for line in text[index + len(marker) :].split("\n") if line] or None

def _extract_warnings(text):
    marker = "\n\nWarnings:\n"
    index = text.find(marker)
    if index < 0:
        return None
    block = text[index + len(marker) :]
    hints_at = block.find("\n\nHints:\n")
    if hints_at >= 0:
        block = block[:hints_at]
    return [line for line in block.split("\n") if line] or None

def _split_batch_header(diff, line_numbers):
    """Split the "batch N:" line a batched diff carries off its body."""
    if not diff:
        return None, diff, line_numbers
    match = _BATCH_HEADER_RE.match(diff)
    if match is None:
        return None, diff, line_numbers
    rest = line_numbers[1:] if line_numbers else line_numbers
    return match.group(0).rstrip("\n"), diff[match.end() :], rest
def _color_diff_line(line: str, theme) -> str:
    without = _GUTTER_RE.sub("", line)
    if without.startswith("+") and not without.startswith("+++"):
        return theme.fg("success", line)
    if without.startswith("-") and not without.startswith("---"):
        return theme.fg("error", line)
    return theme.fg("dim", line)


def _anchor_owner_path(args) -> "str | None":
    """The file an anchor belongs to, per the anchor registry.

    The edit tools accept anchors without a path; the reference resolves that through
    its async preview and shows the file name on the call line, so do the same here.
    """
    from . import anchor_registry

    for key in ("remove_from", "replace_from", "source_from", "anchor", "remove_to", "replace_to"):
        value = args.get(key)
        if not isinstance(value, str) or not value:
            continue
        owner = anchor_registry.owner_of(value.strip().lower())
        if owner:
            return owner.get("path")
    return None


def format_preview(diff: str, theme, expanded: bool = False) -> str:
    """The preview body under a call line: colored diff, capped like a result."""
    lines = diff.split("\n")
    max_lines = 40 if expanded else RESULT_PREVIEW_LINES
    shown = [_color_diff_line(line, theme) for line in lines[:max_lines]]
    if len(lines) > max_lines:
        shown.append(theme.fg("muted", f"... {len(lines) - max_lines} more diff lines"))
    return "\n".join(shown)


def render_edit_call(tool_name: str, args, theme, context=None) -> str:
    """The call line, plus the live preview diff while the tool has not run yet."""
    context = context if isinstance(context, dict) else {}
    args = args if isinstance(args, dict) else {}
    path = args.get("path") if isinstance(args.get("path"), str) else None
    if not path:
        path = _anchor_owner_path(args)
    anchor = None
    if isinstance(args.get("remove_from"), str) and isinstance(args.get("remove_to"), str):
        anchor = f"{args['remove_from']}→{args['remove_to']}"
    elif isinstance(args.get("source_from"), str) and isinstance(args.get("anchor"), str):
        anchor = f"{args['source_from']}→{args['anchor']}"
    elif isinstance(args.get("anchor"), str):
        anchor = args["anchor"]
    elif isinstance(args.get("replace_from"), str) and isinstance(args.get("replace_to"), str):
        anchor = f"{args['replace_from']}→{args['replace_to']}"
    if path:
        path_display = theme.fg("accent", path)
    elif anchor:
        path_display = theme.fg("accent", anchor)
    else:
        path_display = theme.fg("toolOutput", "...")
    text = theme.fg("toolTitle", theme.bold(tool_name)) + " " + path_display

    preview = context.get("preview")
    if not isinstance(preview, dict) or context.get("execution_started"):
        return text
    if preview.get("error"):
        return text + "\n\n" + theme.fg("error", str(preview["error"]))
    diff = preview.get("diff")
    if diff:
        return text + "\n\n" + format_preview(diff, theme, bool(context.get("expanded")))
    return text


def render_edit_result(result, theme, options) -> list:
    options = options or {}
    expanded = bool(options.get("expanded"))
    is_error = bool(options.get("isError"))
    if options.get("isPartial"):
        return [theme.fg("warning", "Editing...")]
    lines: list = []

    if is_error:
        text = _result_text(result).strip()
        if text:
            lines.append("")
            lines.append(theme.fg("error", text))
        return lines
    details = _get_field(result, "details") or {}
    text = _result_text(result)
    sections: list = []
    summary = _extract_summary(text)
    if summary:
        sections.append(summary.split("\n"))

    batch = _get_field(details, "batch")
    if batch is not None and not _get_field(batch, "last", True):
        # A member whose turn in the batch has not come yet.
        batch_id = _get_field(batch, "id")
        if batch_id is not None:
            return [theme.fg("warning", f"In batch {batch_id} (queued)")]
    diff = details.get("diff") if isinstance(details, dict) else getattr(details, "diff", None)
    warnings = details.get("warnings") if isinstance(details, dict) else getattr(details, "warnings", None)
    if not warnings:
        warnings = _extract_warnings(text)
    line_numbers = (
        details.get("diffLineNumbers") if isinstance(details, dict) else getattr(details, "diffLineNumbers", None)
    )
    header, diff, line_numbers = _split_batch_header(diff, line_numbers)
    diff_section = []
    if header is not None:
        diff_section.append(theme.fg("warning", header))
    if diff and line_numbers:
        diff = with_line_numbers(diff, line_numbers)
    if diff:
        diff_lines = diff.split("\n")
        max_lines = 40 if expanded else RESULT_PREVIEW_LINES
        shown = [_color_diff_line(line, theme) for line in diff_lines[:max_lines]]
        if len(diff_lines) > max_lines:
            shown.append(
                theme.fg("muted", f"... {len(diff_lines) - max_lines} more diff lines (")
                + theme.fg("dim", "ctrl+o")
                + theme.fg("muted", " to expand)")
            )
        diff_section.extend(shown)
    if diff_section:
        sections.append(diff_section)
    if warnings:
        sections.append(["Warnings:"] + [theme.fg("warning", warning) for warning in warnings])
    hints = details.get("hints") if isinstance(details, dict) else getattr(details, "hints", None)
    if not hints:
        hints = _extract_hints(text)
    if hints:
        sections.append(["Hints:"] + [theme.fg("dim", hint) for hint in hints])
    if not sections:
        stripped = text.strip()
        if stripped:
            sections.append([theme.fg("toolOutput", line) for line in stripped.split("\n")])
    lines: list = []
    for index, section in enumerate(sections):
        if index:
            lines.append("")
        lines.extend(section)
    return lines


def _cached_hashes(path: str):
    """Anchors the hash store already has cached for a path, without touching the disk."""
    import os

    from . import hash_store

    entry = hash_store._cache_get(path)
    if entry is None:
        try:
            entry = hash_store._cache_get(os.path.realpath(path))
        except OSError:
            entry = None
    return entry["hashes"] if entry else None


def anchor_line_of(anchor: str, path, cwd):
    """The line an anchor points at, per the cached snapshot; None when unknown."""
    from .paths import to_cwd

    if not path or not isinstance(cwd, str):
        return None
    hashes = _cached_hashes(to_cwd(path, cwd))
    if not hashes:
        return None
    try:
        return hashes.index(anchor) + 1
    except ValueError:
        return None


def render_read_call(args, theme, context=None) -> str:
    """Decorate the built-in read call line when the offset is a served anchor.

    Mirrors renderReadCall: a numeric or missing offset needs no suffix; an anchor gets
    ":<line> (<anchor>)" once the line is known, else ":<anchor> +<limit>".
    """
    context = context if isinstance(context, dict) else {}
    args = args if isinstance(args, dict) else {}
    offset = args.get("offset")
    if not isinstance(offset, str) or not offset.strip() or offset.strip().isdigit():
        return None
    from .hashline.parse import parse_hash_ref

    try:
        anchor = parse_hash_ref(offset.strip())["hash"]
    except ValueError:
        return None
    limit = args.get("limit")
    if not (isinstance(limit, int) and not isinstance(limit, bool) and limit >= 1):
        limit = None
    line = anchor_line_of(anchor, args.get("path"), context.get("cwd"))
    if line is None:
        label = f":{anchor}" + (f" +{limit}" if limit is not None else "")
    elif limit is None:
        label = f":{line} ({anchor})"
    else:
        label = f":{line}-{line + limit - 1} ({anchor})"
    base = context.get("builtin_call_line")
    text = base() if callable(base) else theme.fg("toolTitle", theme.bold("read"))
    return text + theme.fg("warning", label)


def render_grep_call(args, theme, context=None) -> str:
    """Port of fmtGrepCall: grep <pattern> <qualifiers>."""
    args = args if isinstance(args, dict) else {}
    pattern = args.get("pattern")
    pattern_display = (
        theme.fg("accent", pattern) if isinstance(pattern, str) and pattern else theme.fg("toolOutput", "...")
    )
    qualifiers = []
    path = args.get("path")
    if isinstance(path, str) and path:
        qualifiers.append(path)
    glob = args.get("glob")
    if isinstance(glob, str) and glob:
        qualifiers.append(glob)
    if args.get("literal") is True:
        qualifiers.append("literal")
    if args.get("ignoreCase") is True:
        qualifiers.append("case-insensitive")
    if isinstance(args.get("context"), (int, float)) and not isinstance(args.get("context"), bool):
        qualifiers.append(f"context {args['context']}")
    if isinstance(args.get("limit"), (int, float)) and not isinstance(args.get("limit"), bool):
        qualifiers.append(f"limit {args['limit']}")
    text = theme.fg("toolTitle", theme.bold("grep")) + " " + pattern_display
    if qualifiers:
        text += " " + theme.fg("dim", " ".join(qualifiers))
    return text


def render_read_result(result, theme, options) -> list:
    """Hashline read: anchored rows with line-number gutters, shown when expanded."""
    options = options or {}
    expanded = bool(options.get("expanded"))
    is_error = bool(options.get("isError"))
    if options.get("isPartial"):
        return [theme.fg("warning", "Reading...")]
    text = _result_text(result).strip()
    lines: list = []
    if is_error:
        if text:
            lines.append(theme.fg("error", text))
        return lines
    if not (expanded and text):
        return lines
    details = _get_field(result, "details") or {}
    args = options.get("args") or {}
    offset = _get_field(details, "offset")
    if offset is None:
        offset = _get_field(args, "offset")
    try:
        offset = int(offset) if offset is not None else 1
    except (TypeError, ValueError):
        offset = 1
    return numbered_read(text, offset).split("\n")


GREP_PREVIEW_LINES = 16
GREP_PREVIEW_LINES_EXPANDED = 40
_GREP_GUTTER_RE = re.compile(r"^\s*\d+(?: │ |[:-]│ )")
_ANCHORED_ROW_RE = re.compile(rf"^[a-z]{{{5}}}│")


def _grep_highlight_pattern(args):
    """The user's pattern as a regex, for highlighting hits; None when unusable."""
    if not isinstance(args, dict):
        return None
    pattern = args.get("pattern")
    if not isinstance(pattern, str) or not pattern:
        return None
    if args.get("literal") is True:
        pattern = re.escape(pattern)
    try:
        return re.compile(pattern, re.IGNORECASE if args.get("ignoreCase") is True else 0)
    except re.error:
        return None


def _highlight_matches(text: str, regex, theme) -> str:
    out = []
    last = 0
    for match in regex.finditer(text):
        if not match.group(0):
            continue
        out.append(text[last : match.start()])
        out.append(theme.fg("accent", match.group(0)))
        last = match.end()
    out.append(text[last:])
    return "".join(out)


def _highlight_hit_row(row: str, regex, theme) -> str:
    anchored = _ANCHORED_ROW_RE.match(row)
    if anchored is None:
        return _highlight_matches(row, regex, theme)
    return anchored.group(0) + _highlight_matches(row[anchored.end() :], regex, theme)


def _style_grep_line(line: str, regex, theme) -> str:
    if line.startswith("=== "):
        return theme.fg("accent", line)
    if line.startswith("[grep:") or line.startswith("... "):
        return theme.fg("dim", line)
    if regex is None:
        return line
    gutter = _GREP_GUTTER_RE.match(line)
    if gutter is None:
        return _highlight_hit_row(line, regex, theme)
    return line[: gutter.end()] + _highlight_hit_row(line[gutter.end() :], regex, theme)


def render_grep_result(result, theme, options) -> list:
    """Hashline grep: preview the anchored hit rows, hits highlighted."""
    options = options or {}
    expanded = bool(options.get("expanded"))
    is_error = bool(options.get("isError"))
    if options.get("isPartial"):
        return [theme.fg("warning", "Searching...")]
    text = _result_text(result).strip()
    if is_error:
        # The reference prefixes grep error text with a newline.
        return ["", theme.fg("error", text)] if text else []
    if not text:
        return []
    regex = _grep_highlight_pattern(options.get("args"))
    all_lines = text.split("\n")
    max_lines = GREP_PREVIEW_LINES_EXPANDED if expanded else GREP_PREVIEW_LINES
    shown = [_style_grep_line(line, regex, theme) for line in all_lines[:max_lines]]
    remaining = len(all_lines) - len(shown)
    if remaining > 0:
        shown.append(
            theme.fg("muted", f"... {remaining} more grep lines (")
            + theme.fg("dim", "ctrl+o")
            + theme.fg("muted", " to expand)")
        )
    return shown
