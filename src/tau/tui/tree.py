"""Session tree selector.

Port of tau-coding-agent `modes/interactive/components/tree-selector.ts`: the
flattened tree with branch connectors and gutters, folding, filters, in-tree
search, labels, and the framed selector chrome.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime
from typing import Callable, Dict, List, Optional, Tuple

from ..coding_agent.paths import shorten_home_path
from .theme import Theme, visible_width

# Filters, in cycle order (app.tree.filter.cycleForward walks this list).
FILTER_MODES = ("default", "no-tools", "user-only", "labeled-only", "all")

FILTER_LABELS = {
    "no-tools": " [no-tools]",
    "user-only": " [user]",
    "labeled-only": " [labeled]",
    "all": " [all]",
}

TREE_GUTTER_WIDTH = 2
MIN_VISIBLE_ANCHOR_CONTENT_WIDTH = 4
MAX_VISIBLE_ANCHOR_CONTENT_WIDTH = 20
MIN_ANCHOR_CONTEXT_WIDTH = 2
MAX_ANCHOR_CONTEXT_WIDTH = 12

_CONTENT_LIMIT = 200
_INDENT_WIDTH = 3

# Help rows: raw key names (the port's decoder output), the label, and whether the
# label comes first. Keys go through _format_key_hints, which collapses a shared
# "ctrl+" prefix the way the reference's compactRawKeys does.
_HELP_ITEMS = (
    (("up", "down"), "move"),
    (("left", "right"), "page"),
    (("ctrl+left", "ctrl+right"), "branch"),
    (("ctrl+x",), "copy"),
    (("shift+l",), "label"),
    (("shift+t",), "label time"),
    (("ctrl+d", "ctrl+t", "ctrl+u", "ctrl+l", "ctrl+a"), "filters", True),
    (("ctrl+o", "shift+ctrl+o"), "cycle", True),
)

_KEY_GLYPHS = {"up": "↑", "down": "↓", "left": "←", "right": "→", "pageUp": "pgup", "pageDown": "pgdn"}

_ESCAPE_RE = re.compile(r"\x1b\[[\x20-\x2f]*[\x30-\x3f]*[@-~]|\x1b\][^\x07]*\x07|\x1b[@-Z\\-_]")

# Filter keys, as the port's decoder names them. "default" is set outright; the other
# four toggle between that mode and their own, matching app.tree.filter.* in the reference.
_FILTER_KEYS = {
    "ctrl+d": ("default", False),
    "ctrl+t": ("no-tools", True),
    "ctrl+u": ("user-only", True),
    "ctrl+l": ("labeled-only", True),
    "ctrl+a": ("all", True),
}


def _slice_by_column(text: str, start: int, width: int, ellipsis: bool = False) -> str:
    """Take `width` visible columns from `start`, keeping escape sequences intact."""
    out: List[str] = []
    visible = 0
    i = 0
    truncated = False
    while i < len(text):
        ch = text[i]
        if ch == "\x1b":
            match = _ESCAPE_RE.match(text, i)
            if match:
                out.append(match.group(0))
                i = match.end()
                continue
            i += 1
            continue
        if visible >= start:
            if visible >= start + width:
                truncated = True
                break
            out.append(ch)
        visible += 1
        i += 1
    result = "".join(out)
    if ellipsis and truncated:
        result = result[:-1] + "…"
    return result


def _format_read_line_range(offset, limit) -> str:
    def parse_number(value):
        if isinstance(value, str) and value.strip():
            try:
                value = float(value)
            except ValueError:
                return None
        if isinstance(value, (int, float)) and value == value and value not in (float("inf"), float("-inf")):
            return int(value)
        return None

    if offset is None and limit is None:
        return ""
    start = 1 if offset is None else parse_number(offset)
    if start is None:
        return ""
    if limit is None:
        return f":{start}"
    count = parse_number(limit)
    if count is None:
        return ""
    end = start + count - 1
    return f":{start}-{end}" if end else f":{start}"


class FlatNode:
    """One session entry plus the visual structure it gets in the current view."""

    __slots__ = (
        "node",
        "indent",
        "show_connector",
        "is_last",
        "gutters",
        "is_virtual_root_child",
    )

    def __init__(self, node: dict, indent: int, show_connector: bool, is_last: bool, gutters, is_virtual_root_child: bool):
        self.node = node
        self.indent = indent
        self.show_connector = show_connector
        self.is_last = is_last
        self.gutters = gutters
        self.is_virtual_root_child = is_virtual_root_child

    @property
    def entry(self) -> dict:
        return self.node["entry"]

    @property
    def entry_id(self) -> str:
        return self.node["entry"]["id"]


class TreeList:
    def __init__(
        self,
        roots: List[dict],
        current_leaf_id: Optional[str],
        max_visible_lines: int,
        theme: Theme,
        initial_selected_id: Optional[str] = None,
        initial_filter_mode: str = "default",
    ):
        self.theme = theme
        self.current_leaf_id = current_leaf_id
        self.max_visible_lines = max_visible_lines
        self.filter_mode = initial_filter_mode
        self.search_query = ""
        self.folded_nodes: set = set()
        self.show_label_timestamps = False
        self.active_path_ids: set = set()
        self.visible_parent_map: Dict[str, Optional[str]] = {}
        self.visible_children_map: Dict[Optional[str], List[str]] = {}
        self.tool_call_map: Dict[str, dict] = {}
        self.multiple_roots = len(roots) > 1
        self.flat_nodes = self._flatten_tree(roots)
        self._build_active_path()
        self.filtered_nodes: List[FlatNode] = []
        self.selected_index = 0
        self._last_selected_id: Optional[str] = None
        self.apply_filter()

        target = initial_selected_id if initial_selected_id is not None else current_leaf_id
        self.selected_index = self._find_nearest_visible_index(target)
        self._remember_selection()

        self.on_select: Optional[Callable[[str], None]] = None
        self.on_cancel: Optional[Callable[[], None]] = None
        self.on_copy: Optional[Callable[[Optional[str]], None]] = None
        self.on_label_edit: Optional[Callable[[str, Optional[str]], None]] = None

    # -- tree structure

    def _contains_active(self, roots: List[dict]) -> Dict[int, bool]:
        """Post-order map of node identity -> subtree holds the active leaf."""
        leaf_id = self.current_leaf_id
        preorder: List[dict] = []
        stack = list(roots)
        while stack:
            node = stack.pop()
            preorder.append(node)
            stack.extend(reversed(node["children"]))
        contains: Dict[int, bool] = {}
        for node in reversed(preorder):
            has = leaf_id is not None and node["entry"]["id"] == leaf_id
            for child in node["children"]:
                if contains.get(id(child)):
                    has = True
            contains[id(node)] = has
        return contains

    def _flatten_tree(self, roots: List[dict]) -> List[FlatNode]:
        result: List[FlatNode] = []
        self.tool_call_map.clear()
        contains = self._contains_active(roots)
        multiple_roots = len(roots) > 1

        # Roots are ordered so the branch holding the active leaf comes first.
        ordered_roots = sorted(roots, key=lambda node: not contains.get(id(node)))
        # Stack items: node, indent, just_branched, show_connector, is_last, gutters, virtual_root_child
        stack: List[tuple] = []
        for index in reversed(range(len(ordered_roots))):
            node = ordered_roots[index]
            self._collect_tool_calls(node)
            stack.append(
                (node, 1 if multiple_roots else 0, multiple_roots, multiple_roots,
                 index == len(ordered_roots) - 1, [], multiple_roots)
            )

        while stack:
            node, indent, just_branched, show_connector, is_last, gutters, virtual_root = stack.pop()
            result.append(FlatNode(node, indent, show_connector, is_last, gutters, virtual_root))

            children = node["children"]
            multiple_children = len(children) > 1
            ordered_children = [c for c in children if contains.get(id(c))] + [c for c in children if not contains.get(id(c))]

            if multiple_children:
                child_indent = indent + 1
            elif just_branched and indent > 0:
                child_indent = indent + 1
            else:
                child_indent = indent

            connector_displayed = show_connector and not virtual_root
            current_display_indent = max(0, indent - 1) if self.multiple_roots else indent
            connector_position = max(0, current_display_indent - 1)
            child_gutters = (
                list(gutters) + [(connector_position, not is_last)] if connector_displayed else list(gutters)
            )

            for index in reversed(range(len(ordered_children))):
                child = ordered_children[index]
                self._collect_tool_calls(child)
                stack.append(
                    (child, child_indent, multiple_children, multiple_children,
                     index == len(ordered_children) - 1, child_gutters, False)
                )

        return result

    def _collect_tool_calls(self, node: dict):
        entry = node["entry"]
        if entry.get("type") != "message":
            return
        message = entry.get("message") or {}
        if message.get("role") != "assistant":
            return
        content = message.get("content")
        if not isinstance(content, list):
            return
        for block in content:
            if isinstance(block, dict) and block.get("type") == "toolCall":
                self.tool_call_map[block.get("id")] = {
                    "name": block.get("name"),
                    "arguments": block.get("arguments") or {},
                }

    def _build_active_path(self):
        self.active_path_ids.clear()
        if not self.current_leaf_id:
            return
        by_id = {flat.entry_id: flat for flat in self.flat_nodes}
        current = self.current_leaf_id
        while current:
            self.active_path_ids.add(current)
            node = by_id.get(current)
            if node is None:
                break
            current = node.entry.get("parentId")

    def _find_nearest_visible_index(self, entry_id: Optional[str]) -> int:
        if not self.filtered_nodes:
            return 0
        by_id = {flat.entry_id: flat for flat in self.flat_nodes}
        visible_index = {flat.entry_id: index for index, flat in enumerate(self.filtered_nodes)}
        current = entry_id
        while current is not None:
            index = visible_index.get(current)
            if index is not None:
                return index
            node = by_id.get(current)
            if node is None:
                break
            current = node.entry.get("parentId")
        return len(self.filtered_nodes) - 1

    def _remember_selection(self):
        if self.filtered_nodes:
            flat = self.filtered_nodes[self.selected_index] if self.selected_index < len(self.filtered_nodes) else None
            if flat is not None:
                self._last_selected_id = flat.entry_id

    # -- filtering

    def apply_filter(self):
        self._remember_selection()
        tokens = [token for token in self.search_query.lower().split() if token]

        filtered: List[FlatNode] = []
        for flat in self.flat_nodes:
            entry = flat.entry
            if entry.get("type") == "usage":
                continue
            is_current_leaf = entry["id"] == self.current_leaf_id
            if entry.get("type") == "message" and (entry.get("message") or {}).get("role") == "assistant" and not is_current_leaf:
                message = entry.get("message") or {}
                stop_reason = message.get("stopReason")
                has_text = self._has_text_content(message.get("content"))
                error_or_aborted = bool(stop_reason) and stop_reason not in ("stop", "toolUse")
                if not has_text and not error_or_aborted:
                    continue

            is_settings_entry = entry.get("type") in (
                "label", "context_edit", "custom", "model_change", "thinking_level_change", "session_info",
            )
            role = (entry.get("message") or {}).get("role")
            if self.filter_mode == "user-only":
                passes = entry.get("type") == "message" and role == "user"
            elif self.filter_mode == "no-tools":
                passes = not is_settings_entry and not (entry.get("type") == "message" and role == "toolResult")
            elif self.filter_mode == "labeled-only":
                passes = flat.node.get("label") is not None
            elif self.filter_mode == "all":
                passes = True
            else:
                passes = not is_settings_entry
            if not passes:
                continue

            if tokens:
                if not all(token in self._searchable_text(flat.node).lower() for token in tokens):
                    continue
            filtered.append(flat)

        if self.folded_nodes:
            skip: set = set()
            for flat in self.flat_nodes:
                parent_id = flat.entry.get("parentId")
                if parent_id is not None and (parent_id in self.folded_nodes or parent_id in skip):
                    skip.add(flat.entry_id)
            filtered = [flat for flat in filtered if flat.entry_id not in skip]

        self.filtered_nodes = filtered
        self._recalculate_visual_structure()

        if self._last_selected_id:
            self.selected_index = self._find_nearest_visible_index(self._last_selected_id)
        elif self.selected_index >= len(self.filtered_nodes):
            self.selected_index = max(0, len(self.filtered_nodes) - 1)
        self._remember_selection()

    def _recalculate_visual_structure(self):
        """Indentation for the filtered view: hidden entries let descendants attach
        to their nearest visible ancestor."""
        if not self.filtered_nodes:
            return
        visible_ids = {flat.entry_id for flat in self.filtered_nodes}
        by_id = {flat.entry_id: flat for flat in self.flat_nodes}

        def nearest_visible_ancestor(entry_id: str) -> Optional[str]:
            node = by_id.get(entry_id)
            current = node.entry.get("parentId") if node else None
            while current is not None:
                if current in visible_ids:
                    return current
                parent = by_id.get(current)
                current = parent.entry.get("parentId") if parent else None
            return None

        visible_parent: Dict[str, Optional[str]] = {}
        visible_children: Dict[Optional[str], List[str]] = {None: []}
        for flat in self.filtered_nodes:
            node_id = flat.entry_id
            ancestor = nearest_visible_ancestor(node_id)
            visible_parent[node_id] = ancestor
            visible_children.setdefault(ancestor, []).append(node_id)

        visible_roots = visible_children[None]
        self.multiple_roots = len(visible_roots) > 1

        filtered_map = {flat.entry_id: flat for flat in self.filtered_nodes}
        stack: List[tuple] = []
        for index in reversed(range(len(visible_roots))):
            stack.append(
                (visible_roots[index], 1 if self.multiple_roots else 0, self.multiple_roots,
                 self.multiple_roots, index == len(visible_roots) - 1, [], self.multiple_roots)
            )

        while stack:
            node_id, indent, just_branched, show_connector, is_last, gutters, virtual_root = stack.pop()
            flat = filtered_map.get(node_id)
            if flat is None:
                continue
            flat.indent = indent
            flat.show_connector = show_connector
            flat.is_last = is_last
            flat.gutters = gutters
            flat.is_virtual_root_child = virtual_root

            children = visible_children.get(node_id) or []
            multiple_children = len(children) > 1
            if multiple_children:
                child_indent = indent + 1
            elif just_branched and indent > 0:
                child_indent = indent + 1
            else:
                child_indent = indent

            connector_displayed = show_connector and not virtual_root
            current_display_indent = max(0, indent - 1) if self.multiple_roots else indent
            connector_position = max(0, current_display_indent - 1)
            child_gutters = (
                list(gutters) + [(connector_position, not is_last)] if connector_displayed else list(gutters)
            )

            for index in reversed(range(len(children))):
                stack.append(
                    (children[index], child_indent, multiple_children, multiple_children,
                     index == len(children) - 1, child_gutters, False)
                )

        self.visible_parent_map = visible_parent
        self.visible_children_map = visible_children

    def _searchable_text(self, node: dict) -> str:
        entry = node["entry"]
        parts: List[str] = []
        if node.get("label"):
            parts.append(node["label"])
        entry_type = entry.get("type")
        if entry_type == "message":
            message = entry.get("message") or {}
            parts.append(message.get("role", ""))
            if message.get("content"):
                parts.append(self._extract_content(message["content"]))
            if message.get("role") == "bashExecution" and message.get("command"):
                parts.append(message["command"])
        elif entry_type == "custom_message":
            parts.append(entry.get("customType", ""))
            content = entry.get("content")
            if isinstance(content, str):
                parts.append(content)
            else:
                parts.append(self._extract_content(content))
        elif entry_type == "compaction":
            parts.append("compaction")
        elif entry_type == "branch_summary":
            parts.append("branch summary")
            parts.append(entry.get("summary", ""))
        elif entry_type == "session_info":
            parts.append("title")
            if entry.get("name"):
                parts.append(entry["name"])
        elif entry_type == "model_change":
            parts.extend(("model", entry.get("modelId", "")))
        elif entry_type == "thinking_level_change":
            parts.extend(("thinking", entry.get("thinkingLevel", "")))
        elif entry_type == "custom":
            parts.extend(("custom", entry.get("customType", "")))
        elif entry_type == "context_edit":
            parts.extend(("context edit", "omit" if entry.get("replacement") is None else "replace", entry.get("targetId", "")))
        elif entry_type == "label":
            parts.extend(("label", entry.get("label") or ""))
        return " ".join(parts)

    # -- rendering

    def get_search_query(self) -> str:
        return self.search_query

    def get_selected_node(self) -> Optional[dict]:
        if 0 <= self.selected_index < len(self.filtered_nodes):
            return self.filtered_nodes[self.selected_index].node
        return None

    def copy_selected(self):
        node = self.get_selected_node()
        self.on_copy(self.get_entry_copy_text(node) if node else None)

    def update_node_label(self, entry_id: str, label: Optional[str], label_timestamp: Optional[str] = None):
        for flat in self.flat_nodes:
            if flat.entry_id == entry_id:
                flat.node["label"] = label
                flat.node["labelTimestamp"] = (label_timestamp or _now_iso()) if label else None
                break

    def _status_labels(self) -> str:
        labels = FILTER_LABELS.get(self.filter_mode, "")
        if self.show_label_timestamps:
            labels += " [+label time]"
        return labels

    def render(self, width: int) -> List[str]:
        theme = self.theme
        if not self.filtered_nodes:
            return [
                theme.fg("muted", "  No entries found"),
                theme.fg("muted", f"  (0/0){self._status_labels()}"),
            ]

        start = max(0, min(self.selected_index - self.max_visible_lines // 2, len(self.filtered_nodes) - self.max_visible_lines))
        end = min(start + self.max_visible_lines, len(self.filtered_nodes))

        rows = []
        for index in range(start, end):
            flat = self.filtered_nodes[index]
            entry = flat.entry
            is_selected = index == self.selected_index
            cursor = theme.fg("accent", "› ") if is_selected else "  "

            display_indent = max(0, flat.indent - 1) if self.multiple_roots else flat.indent
            connector = ""
            if flat.show_connector and not flat.is_virtual_root_child:
                connector = "└─ " if flat.is_last else "├─ "
            connector_position = display_indent - 1 if connector else -1

            is_folded = entry["id"] in self.folded_nodes
            prefix_chars: List[str] = []
            for position in range(display_indent * _INDENT_WIDTH):
                level = position // _INDENT_WIDTH
                within = position % _INDENT_WIDTH
                gutter = next((g for g in flat.gutters if g[0] == level), None)
                if gutter is not None:
                    prefix_chars.append("│" if (gutter[1] and within == 0) else " ")
                elif connector and level == connector_position:
                    if within == 0:
                        prefix_chars.append("└" if flat.is_last else "├")
                    elif within == 1:
                        foldable = self._is_foldable(entry["id"])
                        prefix_chars.append("⊞" if is_folded else ("⊟" if foldable else "─"))
                    else:
                        prefix_chars.append(" ")
                else:
                    prefix_chars.append(" ")
            prefix = "".join(prefix_chars)

            shows_fold_in_connector = flat.show_connector and not flat.is_virtual_root_child
            fold_marker = theme.fg("accent", "⊞ ") if (is_folded and not shows_fold_in_connector) else ""
            path_marker = theme.fg("accent", "• ") if entry["id"] in self.active_path_ids else ""
            label = theme.fg("warning", f"[{flat.node['label']}] ") if flat.node.get("label") else ""
            label_timestamp = ""
            if (
                self.show_label_timestamps
                and flat.node.get("label")
                and flat.node.get("labelTimestamp")
            ):
                label_timestamp = theme.fg("muted", self._format_label_timestamp(flat.node["labelTimestamp"]) + " ")
            content = self._entry_display_text(flat.node, is_selected)
            prefix_part = theme.fg("dim", prefix) + fold_marker + path_marker
            anchor_col = visible_width(prefix_part)
            gutter = cursor
            body = prefix_part + label + label_timestamp + content
            if is_selected:
                gutter = theme.bg("selectedBg", gutter)
                body = theme.bg("selectedBg", body)
            rows.append({"gutter": gutter, "body": body, "anchorCol": anchor_col, "bodyWidth": visible_width(body), "isSelected": is_selected})

        lines = self._render_horizontal_viewport(rows, width)
        lines.append(theme.fg("muted", f"  ({self.selected_index + 1}/{len(self.filtered_nodes)}){self._status_labels()}"))
        return lines

    def _render_horizontal_viewport(self, rows: List[dict], width: int) -> List[str]:
        """Keep the gutter visible; pan the body only when the selected row's anchor
        would otherwise sit too far right to read."""
        theme = self.theme
        viewport_width = max(0, width - TREE_GUTTER_WIDTH)
        max_body_width = max((row["bodyWidth"] for row in rows), default=0)
        max_horizontal_scroll = max(0, max_body_width - viewport_width)
        selected = next((row for row in rows if row["isSelected"]), None)

        horizontal_scroll = 0
        if selected is not None and max_horizontal_scroll > 0:
            min_visible = min(MAX_VISIBLE_ANCHOR_CONTENT_WIDTH, max(MIN_VISIBLE_ANCHOR_CONTENT_WIDTH, viewport_width // 3))
            if selected["anchorCol"] > viewport_width - min_visible:
                context = min(MAX_ANCHOR_CONTEXT_WIDTH, max(MIN_ANCHOR_CONTEXT_WIDTH, viewport_width // 4))
                horizontal_scroll = min(max_horizontal_scroll, selected["anchorCol"] - context)

        lines = []
        for row in rows:
            if horizontal_scroll > 0:
                line = row["gutter"] + _slice_by_column(row["body"], horizontal_scroll, viewport_width, True) + "\x1b[0m"
            else:
                line = row["gutter"] + row["body"]
            lines.append(_truncate_to_width(line, width, ""))
        return lines

    def _entry_display_text(self, node: dict, is_selected: bool) -> str:
        theme = self.theme
        entry = node["entry"]
        entry_type = entry.get("type")

        def normalize(text: str) -> str:
            return re.sub(r"[\n\t]", " ", text).strip()

        result = ""
        if entry_type == "message":
            message = entry.get("message") or {}
            role = message.get("role")
            if role == "user":
                result = theme.fg("accent", "user: ") + normalize(self._extract_content(message.get("content")))
            elif role == "assistant":
                text = normalize(self._extract_content(message.get("content")))
                if text:
                    result = theme.fg("success", "assistant: ") + text
                elif message.get("stopReason") == "aborted":
                    result = theme.fg("success", "assistant: ") + theme.fg("muted", "(aborted)")
                elif message.get("errorMessage"):
                    result = theme.fg("success", "assistant: ") + theme.fg("error", normalize(message["errorMessage"])[:80])
                else:
                    result = theme.fg("success", "assistant: ") + theme.fg("muted", "(no content)")
            elif role == "toolResult":
                tool_call = self.tool_call_map.get(message.get("toolCallId")) if message.get("toolCallId") else None
                if tool_call:
                    result = theme.fg("muted", self._format_tool_call(tool_call["name"], tool_call["arguments"]))
                else:
                    result = theme.fg("muted", f"[{message.get('toolName') or 'tool'}]")
            elif role == "bashExecution":
                result = theme.fg("dim", "[bash]: " + normalize(message.get("command") or ""))
            else:
                result = theme.fg("dim", f"[{role}]")
        elif entry_type == "custom_message":
            content = entry.get("content")
            if isinstance(content, str):
                text = content
            else:
                text = "".join(
                    block.get("text", "")
                    for block in (content or [])
                    if isinstance(block, dict) and block.get("type") == "text"
                )
            result = theme.fg("customMessageLabel", f"[{entry.get('customType', '')}]: ") + normalize(text)
        elif entry_type == "compaction":
            tokens = round(entry.get("tokensBefore", 0) / 1000)
            result = theme.fg("borderAccent", f"[compaction: {tokens}k tokens]")
        elif entry_type == "branch_summary":
            result = theme.fg("warning", "[branch summary]: ") + normalize(entry.get("summary", ""))
        elif entry_type == "model_change":
            result = theme.fg("dim", f"[model: {entry.get('modelId')}]")
        elif entry_type == "thinking_level_change":
            result = theme.fg("dim", f"[thinking: {entry.get('thinkingLevel')}]")
        elif entry_type == "custom":
            result = theme.fg("dim", f"[custom: {entry.get('customType')}]")
        elif entry_type == "context_edit":
            action = "omit" if entry.get("replacement") is None else "replace"
            result = theme.fg("dim", f"[context {action}: {entry.get('targetId')}]")
        elif entry_type == "label":
            result = theme.fg("dim", f"[label: {entry.get('label') or '(cleared)'}]")
        elif entry_type == "session_info":
            if entry.get("name"):
                result = theme.fg("dim", "[title: ") + theme.fg("dim", entry["name"]) + theme.fg("dim", "]")
            else:
                result = theme.fg("dim", "[title: ") + theme.italic(theme.fg("dim", "empty")) + theme.fg("dim", "]")

        return theme.bold(result) if is_selected else result

    def _format_label_timestamp(self, timestamp: str) -> str:
        try:
            date = datetime.fromisoformat(timestamp.replace("Z", "+00:00")).astimezone()
        except ValueError:
            return timestamp
        now = datetime.now().astimezone()
        time = date.strftime("%H:%M")
        if (date.year, date.month, date.day) == (now.year, now.month, now.day):
            return time
        if date.year == now.year:
            return f"{date.month}/{date.day} {time}"
        return f"{date.year % 100}/{date.month}/{date.day} {time}"

    def _extract_content(self, content) -> str:
        return self._extract_full_content(content)[:_CONTENT_LIMIT]

    def _extract_full_content(self, content) -> str:
        if isinstance(content, str):
            return content
        if not isinstance(content, list):
            return ""
        return "".join(
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )

    def get_entry_copy_text(self, node: dict) -> Optional[str]:
        entry = node["entry"]
        entry_type = entry.get("type")
        text = None
        if entry_type == "message":
            message = entry.get("message") or {}
            if message.get("role") == "bashExecution":
                text = message.get("command")
            elif "content" in message:
                text = self._extract_full_content(message.get("content"))
                if not text and message.get("role") == "assistant":
                    text = message.get("errorMessage")
        elif entry_type == "custom_message":
            text = self._extract_full_content(entry.get("content"))
        elif entry_type == "compaction":
            text = entry.get("summary")
        elif entry_type == "branch_summary":
            text = entry.get("summary")
        return text if (text and text.strip()) else None

    def _has_text_content(self, content) -> bool:
        if isinstance(content, str):
            return bool(content.strip())
        if not isinstance(content, list):
            return False
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text")
                if text and text.strip():
                    return True
        return False

    def _format_tool_call(self, name: str, arguments: dict) -> str:
        home = os.environ.get("HOME") or os.environ.get("USERPROFILE") or ""
        if name == "read":
            path = shorten_home_path(str(arguments.get("path") or arguments.get("file_path") or ""), home)
            return f"[read: {path}{_format_read_line_range(arguments.get('offset'), arguments.get('limit'))}]"
        if name == "write":
            path = shorten_home_path(str(arguments.get("path") or arguments.get("file_path") or ""), home)
            return f"[write: {path}]"
        if name == "edit":
            path = shorten_home_path(str(arguments.get("path") or arguments.get("file_path") or ""), home)
            return f"[edit: {path}]"
        if name == "bash":
            raw = str(arguments.get("command") or "")
            command = re.sub(r"[\n\t]", " ", raw).strip()[:50]
            return f"[bash: {command}{'...' if len(raw) > 50 else ''}]"
        if name == "grep":
            path = shorten_home_path(str(arguments.get("path") or "."), home)
            return f"[grep: /{arguments.get('pattern', '')}/ in {path}]"
        if name == "find":
            path = shorten_home_path(str(arguments.get("path") or "."), home)
            return f"[find: {arguments.get('pattern', '')} in {path}]"
        if name == "ls":
            path = shorten_home_path(str(arguments.get("path") or "."), home)
            return f"[ls: {path}]"
        raw = json.dumps(arguments)
        return f"[{name}: {raw[:40]}{'...' if len(raw) > 40 else ''}]"

    # -- folding and navigation

    def _is_foldable(self, entry_id: str) -> bool:
        children = self.visible_children_map.get(entry_id)
        if not children:
            return False
        parent_id = self.visible_parent_map.get(entry_id)
        if parent_id is None:
            return True
        siblings = self.visible_children_map.get(parent_id)
        return siblings is not None and len(siblings) > 1

    def _find_branch_segment_start(self, direction: str) -> int:
        if not self.filtered_nodes:
            return self.selected_index
        selected_id = self.filtered_nodes[self.selected_index].entry_id
        index_by_id = {flat.entry_id: index for index, flat in enumerate(self.filtered_nodes)}
        current = selected_id
        if direction == "down":
            while True:
                children = self.visible_children_map.get(current) or []
                if not children:
                    return index_by_id.get(current, self.selected_index)
                if len(children) > 1:
                    return index_by_id.get(children[0], self.selected_index)
                current = children[0]

        while True:
            parent_id = self.visible_parent_map.get(current)
            if parent_id is None:
                return index_by_id.get(current, self.selected_index)
            children = self.visible_children_map.get(parent_id) or []
            if len(children) > 1:
                segment_start = index_by_id.get(current)
                if segment_start is not None and segment_start < self.selected_index:
                    return segment_start
            current = parent_id

    def _set_filter(self, mode: str):
        self.filter_mode = mode
        self.folded_nodes.clear()
        self.apply_filter()

    def _toggle_filter(self, mode: str):
        self._set_filter("default" if self.filter_mode == mode else mode)

    def _cycle_filter(self, step: int):
        index = FILTER_MODES.index(self.filter_mode)
        self._set_filter(FILTER_MODES[(index + step) % len(FILTER_MODES)])

    # -- keys

    def handle_key(self, key: str, info: dict) -> None:
        """Handle one key. `info` carries `char` for printable input and `modifiers`
        for arrows (1 shift, 2 alt, 4 ctrl)."""
        # Ctrl+arrow reaches the decoder as a plain arrow plus the ctrl modifier bit.
        if key in ("left", "right") and info.get("modifiers", 0) & 4:
            key = "ctrl+" + key
        if key == "up":
            self.selected_index = len(self.filtered_nodes) - 1 if self.selected_index == 0 else self.selected_index - 1
        elif key == "down":
            self.selected_index = 0 if self.selected_index == len(self.filtered_nodes) - 1 else self.selected_index + 1
        elif key == "ctrl+left" or key == "alt+left":
            current = self.filtered_nodes[self.selected_index].entry_id if self.filtered_nodes else None
            if current and self._is_foldable(current) and current not in self.folded_nodes:
                self.folded_nodes.add(current)
                self.apply_filter()
            else:
                self.selected_index = self._find_branch_segment_start("up")
        elif key == "ctrl+right" or key == "alt+right":
            current = self.filtered_nodes[self.selected_index].entry_id if self.filtered_nodes else None
            if current and current in self.folded_nodes:
                self.folded_nodes.discard(current)
                self.apply_filter()
            else:
                self.selected_index = self._find_branch_segment_start("down")
        elif key in ("left", "pageup"):
            self.selected_index = max(0, self.selected_index - self.max_visible_lines)
        elif key in ("right", "pagedown"):
            self.selected_index = min(len(self.filtered_nodes) - 1, self.selected_index + self.max_visible_lines)
        elif key in ("enter", "tab"):
            node = self.get_selected_node()
            if node and self.on_select:
                self.on_select(node["entry"]["id"])
        elif key == "ctrl+x":
            self.copy_selected()
        elif key == "escape":
            if self.search_query:
                self.search_query = ""
                self.folded_nodes.clear()
                self.apply_filter()
            elif self.on_cancel:
                self.on_cancel()
        elif key in _FILTER_KEYS:
            mode, toggles = _FILTER_KEYS[key]
            if toggles:
                self._toggle_filter(mode)
            else:
                self._set_filter(mode)
        elif key == "ctrl+o":
            if info.get("modifiers", 0) & 1:
                self._cycle_filter(-1)
            else:
                self._cycle_filter(1)
        elif key == "backspace":
            if self.search_query:
                self.search_query = self.search_query[:-1]
                self.folded_nodes.clear()
                self.apply_filter()
        elif key == "char":
            char = info.get("char", "")
            if char == "L":
                node = self.get_selected_node()
                if node and self.on_label_edit:
                    self.on_label_edit(node["entry"]["id"], node.get("label"))
            elif char == "T":
                self.show_label_timestamps = not self.show_label_timestamps
            elif char:
                self.search_query += char
                self.folded_nodes.clear()
                self.apply_filter()


class LabelInput:
    """Single-line label editor shown under the tree (LabelInput in the reference)."""

    def __init__(self, entry_id: str, current_label: Optional[str], theme: Theme):
        self.entry_id = entry_id
        self.text = current_label or ""
        self.col = len(self.text)
        self.theme = theme
        self.on_submit: Optional[Callable[[str, Optional[str]], None]] = None
        self.on_cancel: Optional[Callable[[], None]] = None

    def render(self, width: int) -> List[str]:
        theme = self.theme
        available = max(0, width - 2)
        shown = self.text[:available]
        caret = " " if self.col >= len(shown) else ""
        return [
            _truncate_to_width("  " + theme.fg("muted", "Label (empty to remove):"), width),
            _truncate_to_width("  " + shown + caret, width),
            _truncate_to_width("  " + theme.fg("muted", "enter save · esc cancel"), width),
        ]

    def handle_key(self, key: str, info: dict) -> None:
        if key in ("enter", "tab"):
            value = self.text.strip()
            if self.on_submit:
                self.on_submit(self.entry_id, value or None)
        elif key == "escape":
            if self.on_cancel:
                self.on_cancel()
        elif key == "backspace":
            if self.col > 0:
                self.text = self.text[: self.col - 1] + self.text[self.col :]
                self.col -= 1
        elif key == "left":
            self.col = max(0, self.col - 1)
        elif key == "right":
            self.col = min(len(self.text), self.col + 1)
        elif key == "char":
            char = info.get("char", "")
            if char:
                self.text = self.text[: self.col] + char + self.text[self.col :]
                self.col += len(char)


class TreeSelector:
    """The framed /tree overlay: title, help, search line, tree rows, label input."""

    def __init__(
        self,
        roots: List[dict],
        current_leaf_id: Optional[str],
        terminal_height: int,
        theme: Theme,
        on_select: Callable[[str], None],
        on_cancel: Callable[[], None],
        on_label_change: Optional[Callable[[str, Optional[str]], None]] = None,
        initial_selected_id: Optional[str] = None,
        initial_filter_mode: str = "default",
    ):
        self.theme = theme
        self.on_label_change = on_label_change
        self.max_visible_lines = max(5, terminal_height // 2)
        self.tree = TreeList(
            roots, current_leaf_id, self.max_visible_lines, theme, initial_selected_id, initial_filter_mode
        )
        self.tree.on_select = on_select
        self.tree.on_cancel = on_cancel
        self.tree.on_copy = self._copy
        self.tree.on_label_edit = self._show_label_input
        self.label_input: Optional[LabelInput] = None
        # Escape closes the selector; on_cancel is what the host passes for that.
        self.on_close: Optional[Callable[[], None]] = on_cancel
        self.on_copy_text: Optional[Callable[[Optional[str]], None]] = None
        self.captures_viewport_input = True

    def _copy(self, text: Optional[str]):
        if self.on_copy_text:
            self.on_copy_text(text)

    def _show_label_input(self, entry_id: str, current_label: Optional[str]):
        self.label_input = LabelInput(entry_id, current_label, self.theme)
        self.label_input.on_submit = self._submit_label
        self.label_input.on_cancel = self._hide_label_input

    def _submit_label(self, entry_id: str, label: Optional[str]):
        self.tree.update_node_label(entry_id, label)
        if self.on_label_change:
            self.on_label_change(entry_id, label)
        self._hide_label_input()

    def _hide_label_input(self):
        self.label_input = None

    def render(self, width: int) -> List[str]:
        theme = self.theme
        border = "─" * max(0, width)
        lines = [
            "",
            theme.fg("border", border),
            theme.bold("   Session Tree"),
        ]
        lines.extend(self._help_lines(width))
        lines.append(self._search_line(width))
        lines.append(theme.fg("border", border))
        lines.append("")
        if self.label_input is not None:
            lines.extend(self.label_input.render(width))
        else:
            lines.extend(self.tree.render(width))
        lines.append("")
        lines.append(theme.fg("border", border))
        return lines

    def _search_line(self, width: int) -> str:
        theme = self.theme
        query = self.tree.get_search_query()
        line = "  " + theme.fg("muted", "Type to search:") + (" " + theme.fg("accent", query) if query else " ")
        return _truncate_to_width(line, width)

    def _help_lines(self, width: int) -> List[str]:
        theme = self.theme
        lines: List[str] = []
        current = ""
        for item in _HELP_ITEMS:
            keys = _format_key_hints(item[0])
            label = item[1]
            label_first = len(item) > 2 and item[2]
            text = f"{label} {keys}" if label_first else f"{keys} {label}"
            candidate = current + " · " + text if current else "  " + text
            if not current or visible_width(candidate) <= width:
                current = candidate
                continue
            lines.append(current.rstrip())
            current = "  " + text
        if current:
            lines.append(current.rstrip())
        return [theme.fg("muted", line) for line in lines]

    def handle_key(self, key: str, info: dict) -> None:
        if self.label_input is not None:
            self.label_input.handle_key(key, info)
            return
        if key == "escape" and not self.tree.search_query:
            if self.on_close:
                self.on_close()
            return
        self.tree.handle_key(key, info)


def _truncate_to_width(text: str, width: int, fill: str = "") -> str:
    if visible_width(text) <= width:
        return text
    out: List[str] = []
    visible = 0
    i = 0
    while i < len(text) and visible < width:
        ch = text[i]
        if ch == "\x1b":
            match = _ESCAPE_RE.match(text, i)
            if match:
                out.append(match.group(0))
                i = match.end()
                continue
            i += 1
            continue
        out.append(ch)
        visible += 1
        i += 1
    out.append("\x1b[0m")
    return "".join(out) + fill



def _format_key_hints(keys) -> str:
    """Render key names the way the reference formats its keybinding hints: arrows
    become glyphs, and keys sharing a modifier prefix collapse onto it."""
    if len(keys) == 1:
        raw = keys[0]
    else:
        parts = []
        for key in keys:
            index = key.rfind("+")
            if index == -1:
                parts.append(("", key))
            else:
                parts.append((key[: index + 1], key[index + 1 :]))
        prefix = parts[0][0]
        if prefix and all(part[0] == prefix for part in parts):
            raw = prefix + "/".join(part[1] for part in parts)
        else:
            raw = "/".join(keys)
    for name, glyph in _KEY_GLYPHS.items():
        raw = re.sub(rf"\b{name}\b", glyph, raw)
    return raw


def _now_iso() -> str:
    from datetime import datetime as _dt

    return _dt.now().astimezone().isoformat()