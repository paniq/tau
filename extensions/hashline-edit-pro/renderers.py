"""Port of src/replace-render.ts — TUI render functions for the hashline tools.

These are consulted by tau's TUI (via the extension host) instead of the node build's
component system: render functions return plain styled strings / lines of strings using
tau's theme. The edit tools show an anchored, colored diff; the call line shows the tool
name plus the path or anchor range.
"""

from __future__ import annotations

import re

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


def render_edit_call(tool_name: str, args, theme) -> str:
    args = args if isinstance(args, dict) else {}
    path = args.get("path") if isinstance(args.get("path"), str) else None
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

    if diff:
        diff_lines = diff.split("\n")
        max_lines = 40 if expanded else RESULT_PREVIEW_LINES
        shown = [_color_diff_line(line, theme) for line in diff_lines[:max_lines]]
        if len(diff_lines) > max_lines:
            shown.append(theme.fg("muted", f"... {len(diff_lines) - max_lines} more diff lines"))
        lines.append("")
        lines.extend(shown)

    if warnings:
        lines.append("")
        for warning in warnings:
            lines.append(theme.fg("warning", warning))

    if not lines:
        text = _result_text(result).strip()
        if text:
            lines.append("")
            for line in text.split("\n"):
                lines.append(theme.fg("toolOutput", line))
    return lines


def render_read_result(result, theme, options) -> list:
    """Hashline read: anchored rows, shown when expanded (like the built-in read)."""
    options = options or {}
    expanded = bool(options.get("expanded"))
    is_error = bool(options.get("isError"))
    text = _result_text(result).strip()
    lines: list = []
    if is_error and text:
        lines.append("")
        lines.append(theme.fg("error", text))
    elif expanded and text:
        lines.append("")
        for shown in text.split("\n")[:50]:
            lines.append(theme.fg("toolOutput", shown))
    return lines


def render_grep_result(result, theme, options) -> list:
    """Hashline grep: preview the anchored hit rows."""
    options = options or {}
    expanded = bool(options.get("expanded"))
    is_error = bool(options.get("isError"))
    text = _result_text(result).strip()
    lines: list = []
    if is_error and text:
        lines.append("")
        lines.append(theme.fg("error", text))
        return lines
    if text:
        all_lines = text.split("\n")
        preview = all_lines if expanded else all_lines[:15]
        lines.append("")
        lines.extend(theme.fg("toolOutput", line) for line in preview)
        remaining = len(all_lines) - len(preview)
        if remaining > 0:
            lines.append(theme.fg("muted", f"... ({remaining} more lines,") + " " + theme.fg("dim", "ctrl+o") + theme.fg("muted", " to expand)"))
    return lines
