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


def render_edit_call(tool_name: str, args, theme) -> str:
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
    return theme.fg("toolTitle", theme.bold(tool_name)) + " " + path_display


def render_edit_result(result, theme, options) -> list:
    options = options or {}
    expanded = bool(options.get("expanded"))
    is_error = bool(options.get("isError"))
    lines: list = []

    if is_error:
        text = _result_text(result).strip()
        if text:
            lines.append("")
            lines.append(theme.fg("error", text))
        return lines

    details = _get_field(result, "details") or {}
    diff = details.get("diff") if isinstance(details, dict) else getattr(details, "diff", None)
    warnings = details.get("warnings") if isinstance(details, dict) else getattr(details, "warnings", None)
    line_numbers = (
        details.get("diffLineNumbers") if isinstance(details, dict) else getattr(details, "diffLineNumbers", None)
    )
    if diff and line_numbers:
        diff = with_line_numbers(diff, line_numbers)
    if diff:
        diff_lines = diff.split("\n")
        max_lines = 40 if expanded else RESULT_PREVIEW_LINES
        shown = [_color_diff_line(line, theme) for line in diff_lines[:max_lines]]
        if len(diff_lines) > max_lines:
            shown.append(theme.fg("muted", f"... {len(diff_lines) - max_lines} more diff lines"))
        lines.extend(shown)

    if warnings:
        # Sections are separated by a blank line, as buildAppliedText joins them.
        if lines:
            lines.append("")
        for warning in warnings:
            lines.append(theme.fg("warning", warning))

    if not lines:
        text = _result_text(result).strip()
        if text:
            for line in text.split("\n"):
                lines.append(theme.fg("toolOutput", line))
    return lines


def render_read_result(result, theme, options) -> list:
    """Hashline read: anchored rows with line-number gutters, shown when expanded."""
    options = options or {}
    expanded = bool(options.get("expanded"))
    is_error = bool(options.get("isError"))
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
