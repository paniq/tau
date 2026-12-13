"""Markdown rendering for the transcript.

Port of tau-tui's `components/markdown.ts`: a block parser plus a renderer that emits
styled segment lines. Blocks are headings, paragraphs, code fences, lists (nested and
ordered), tables, blockquotes, horizontal rules, HTML and display math. Spacing between
blocks follows the reference: a blank line after a heading, code block, table, quote or
rule, but not after a paragraph that is followed by a list or a blank line.
"""

from __future__ import annotations

import re
from typing import Callable, Dict, List, Optional, Tuple

# A rendered line is a list of (text, style) segments; style keys are fg, bg, bold,
# italic, strikethrough, underline.
Segment = Tuple[str, Dict]
Line = List[Segment]

_FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})\s*([^\s`]*)")
_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
_HR_RE = re.compile(r"^\s{0,3}((\*\s*){3,}|(-\s*){3,}|(_\s*){3,})$")
_QUOTE_RE = re.compile(r"^\s{0,3}> ?")
_BULLET_RE = re.compile(r"^(\s*)([-*+])\s+(.*)$")
_ORDERED_RE = re.compile(r"^(\s*)(\d{1,9})([.)])\s+(.*)$")
_TABLE_DELIMITER_RE = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$")
_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?(?:-->|$)")
_TASK_RE = re.compile(r"^\[([ xX])\]\s+(.*)$")


class Block:
    """One parsed block of the source markdown."""


    def __init__(self, kind: str, **fields):
        self.kind = kind
        self.__dict__.update(fields)

    def __repr__(self):
        fields = {key: value for key, value in self.__dict__.items() if key != "kind"}
        return f"Block({self.kind!r}, {fields})"


def parse_blocks(text: str) -> List[Block]:
    """Split markdown into blocks. Line based, but it handles the constructs the
    reference renders: fences, headings, rules, quotes, tables, nested lists, math."""
    text = _HTML_COMMENT_RE.sub("", text)
    lines = text.split("\n")
    blocks: List[Block] = []
    index = 0
    total = len(lines)

    while index < total:
        line = lines[index]
        stripped = line.strip()

        if not stripped:
            # A run of blank lines is one "space" block, which the renderer draws as a
            # single empty line between blocks.
            while index < total and not lines[index].strip():
                index += 1
            if not blocks or blocks[-1].kind != "space":
                blocks.append(Block("space"))
            continue

        fence = _FENCE_RE.match(line)
        if fence:
            marker = fence.group(1)
            lang = fence.group(2) or None
            index += 1
            body: List[str] = []
            while index < total:
                closing = _FENCE_RE.match(lines[index])
                if closing and closing.group(1)[0] == marker[0] and len(closing.group(1)) >= len(marker):
                    index += 1
                    break
                body.append(lines[index])
                index += 1
            blocks.append(Block("code", lang=lang, text="\n".join(body)))
            continue

        if stripped.startswith("$$"):
            body, index = _read_math(lines, index)
            blocks.append(Block("math", text=body))
            continue

        if _HR_RE.match(line):
            blocks.append(Block("hr"))
            index += 1
            continue

        heading = _HEADING_RE.match(line)
        if heading:
            blocks.append(Block("heading", depth=len(heading.group(1)), text=heading.group(2)))
            index += 1
            continue

        if _QUOTE_RE.match(line):
            quoted: List[str] = []
            while index < total and _QUOTE_RE.match(lines[index]):
                quoted.append(_QUOTE_RE.sub("", lines[index]))
                index += 1
            blocks.append(Block("quote", blocks=parse_blocks("\n".join(quoted))))
            continue

        if "|" in line and index + 1 < total and _TABLE_DELIMITER_RE.match(lines[index + 1]):
            table, index = _read_table(lines, index)
            if table is not None:
                blocks.append(table)
                continue

        list_block, index = _read_list(lines, index)
        if list_block is not None:
            blocks.append(list_block)
            continue

        paragraph: List[str] = []
        while index < total:
            current = lines[index]
            if not current.strip() or _starts_block(lines, index):
                break
            paragraph.append(current.strip())
            index += 1
        if paragraph:
            blocks.append(Block("paragraph", text="\n".join(paragraph)))
        else:
            index += 1

    while blocks and blocks[-1].kind == "space":
        blocks.pop()
    return blocks


def _starts_block(lines: List[str], index: int) -> bool:
    """Whether the line begins a new block (so a paragraph stops here)."""
    if index == 0:
        return False
    line = lines[index]
    return bool(
        _FENCE_RE.match(line)
        or _HEADING_RE.match(line)
        or _HR_RE.match(line)
        or _QUOTE_RE.match(line)
        or _BULLET_RE.match(line)
        or _ORDERED_RE.match(line)
        or line.strip().startswith("$$")
    )


def _read_math(lines: List[str], index: int) -> Tuple[str, int]:
    first = lines[index].strip()
    if first.endswith("$$") and len(first) > 4:
        return first[2:-2], index + 1
    opening = first[2:]
    body = [opening] if opening.strip() else []
    index += 1
    while index < len(lines) and not lines[index].strip().endswith("$$"):
        body.append(lines[index])
        index += 1
    if index < len(lines):
        tail = lines[index].strip()
        if tail != "$$":
            body.append(tail[:-2])
        index += 1
    return "\n".join(body), index


def _split_row(line: str) -> List[str]:
    text = line.strip()
    if text.startswith("|"):
        text = text[1:]
    if text.endswith("|"):
        text = text[:-1]
    return [cell.strip() for cell in text.split("|")]


def _read_table(lines: List[str], index: int) -> Tuple[Optional[Block], int]:
    header = _split_row(lines[index])
    alignments = []
    for cell in _split_row(lines[index + 1]):
        cell = cell.strip()
        if cell.startswith(":") and cell.endswith(":"):
            alignments.append("center")
        elif cell.endswith(":"):
            alignments.append("right")
        else:
            alignments.append("left")
    rows: List[List[str]] = []
    cursor = index + 2
    while cursor < len(lines):
        line = lines[cursor]
        if not line.strip() or not "|" in line:
            break
        rows.append(_split_row(line))
        cursor += 1
    return Block("table", header=header, rows=rows, alignments=alignments), cursor


def _read_list(lines: List[str], index: int) -> Tuple[Optional[Block], int]:
    """Read a list, including nested ones. Indentation decides the nesting level."""
    first = _BULLET_RE.match(lines[index]) or _ORDERED_RE.match(lines[index])
    if first is None:
        return None, index
    base_indent = len(first.group(1))
    ordered = bool(_ORDERED_RE.match(lines[index]))
    start = int(_ORDERED_RE.match(lines[index]).group(2)) if ordered else 1

    items: List[Dict] = []
    cursor = index
    loose = False
    total = len(lines)

    while cursor < total:
        line = lines[cursor]
        if not line.strip():
            # A blank line inside a list makes it loose, and only continues the list
            # when the next non-blank line is indented far enough to belong.
            lookahead = cursor + 1
            while lookahead < total and not lines[lookahead].strip():
                lookahead += 1
            if lookahead >= total:
                break
            following = lines[lookahead]
            following_indent = len(following) - len(following.lstrip())
            following_numbered = _ORDERED_RE.match(following)
            following_marker = _BULLET_RE.match(following) or following_numbered
            same_kind = following_marker is not None and (following_numbered is not None) == ordered
            # The list continues (and becomes loose) when the next line is another item
            # of the same kind or indented content of the last one. Anything else ends it
            # with the blank line acting as a plain separator.
            continues_as_item = same_kind and following_indent >= base_indent
            continues_as_content = following_indent > base_indent
            if not (continues_as_item or continues_as_content):
                break
            loose = True
            cursor = lookahead
            continue

        indent = len(line) - len(line.lstrip())
        bullet = _BULLET_RE.match(line)
        numbered = _ORDERED_RE.match(line)
        marker = bullet or numbered
        if marker is not None and indent >= base_indent:
            item_indent = len(marker.group(1))
            # A switch between "-" and "1." starts a new list; the caller picks it up.
            item_ordered = numbered is not None
            if item_ordered == ordered and item_indent == base_indent:
                text = marker.group(4) if item_ordered else marker.group(3)
                task = None
                task_match = _TASK_RE.match(text)
                if task_match:
                    task = task_match.group(1).lower() == "x"
                    text = task_match.group(2)
                items.append({"text": text, "task": task, "checked": bool(task), "blocks": []})
                cursor += 1
                continue
        if items and indent > base_indent:
            # Nested content: gather the indented run and parse it as blocks.
            nested: List[str] = []
            while cursor < total:
                current = lines[cursor]
                if not current.strip():
                    nested.append("")
                    cursor += 1
                    continue
                if len(current) - len(current.lstrip()) <= base_indent:
                    break
                nested.append(current[base_indent + 1 :])
                cursor += 1
            # Blank lines that trail the nested content belong to the separator after
            # the list, not to the item, so hand them back to the caller.
            while nested and not nested[-1].strip():
                nested.pop()
                cursor -= 1
            if items:
                items[-1]["blocks"].extend(parse_blocks("\n".join(nested)))
            continue
        break

    # A list item's own paragraphs become blocks so quotes and code inside them render.
    for item in items:
        if item["text"]:
            # The marker's own text is the item's first paragraph; nested content
            # (a sub-list, a quote, a fence) follows it in blocks.
            item["blocks"].insert(0, Block("paragraph", text=item["text"]))
    return Block("list", ordered=ordered, start=start, loose=loose, items=items), cursor


# -- inline parsing ---------------------------------------------------------------

_INLINE_RE = re.compile(
    r"(?<!\$)\$(?!\s)(?:[^$\n]|\\\$)+?(?<!\s)\$(?!\$)"  # $inline math$
    r"|\*\*\S(?:.*?\S)?\*\*"                            # **bold**
    r"|__\S(?:.*?\S)?__"                               # __bold__
    r"|~~\S(?:.*?\S)?~~"                               # ~~strike~~
    r"|`[^`]+`"                                        # `code`
    r"|\[[^\]]+\]\([^)\s]+(?:\s+\"[^\"]*\")?\)"        # [link](url)
    r"|(?<!\w)https?://[^\s<>)\"]+"                    # autolink
    r"|\*\S(?:.*?\S)?\*"                               # *italic*
)


def parse_inline(text: str) -> List[Segment]:
    """Split inline markdown into styled segments."""
    segments: List[Segment] = []
    position = 0
    for match in _INLINE_RE.finditer(text):
        if match.start() > position:
            segments.append((text[position : match.start()], {}))
        token = match.group(0)
        if token.startswith("$"):
            segments.append((token[1:-1], {"math": token[1:-1]}))
        elif token.startswith("**") or token.startswith("__"):
            segments.append((token[2:-2], {"bold": True}))
        elif token.startswith("~~"):
            segments.append((token[2:-2], {"strikethrough": True}))
        elif token.startswith("`"):
            segments.append((token[1:-1], {"code": True}))
        elif token.startswith("["):
            close = token.index("](")
            label = token[1:close]
            url = token[close + 2 :].rstrip(")")
            if url.startswith("<") and url.endswith(">"):
                url = url[1:-1]
            segments.append((label, {"link": url}))
        elif token.startswith("http"):
            # A sentence's trailing punctuation is not part of the link.
            url = token.rstrip(".,;:!?")
            segments.append((url, {"link": url}))
        else:
            segments.append((token[1:-1], {"italic": True}))
        position = match.end()
    if position < len(text):
        segments.append((text[position:], {}))
    return segments or [(text, {})]


# -- rendering --------------------------------------------------------------------


class MarkdownRenderer:
    """Renders parsed blocks into styled segment lines at a given width."""

    def __init__(
        self,
        theme,
        visible_width: Callable[[str], int],
        highlight: Optional[Callable[[str, Optional[str]], List[str]]] = None,
        mermaid: Optional[Callable[[str, int], Optional[List[str]]]] = None,
        latex: Optional[Callable[[str], Optional[str]]] = None,
        link: Optional[Callable[[str, str], str]] = None,
        default_fg: Optional[str] = None,
        default_italic: bool = False,
    ):
        self.theme = theme
        self.visible_width = visible_width
        self._highlight = highlight
        self._mermaid = mermaid
        self._latex = latex
        self._link = link
        self.default_fg = default_fg
        self.default_italic = default_italic

    # -- entry point

    def render(self, text: str, width: int) -> List[Line]:
        blocks = parse_blocks(text)
        out: List[Line] = []
        for index, block in enumerate(blocks):
            next_kind = blocks[index + 1].kind if index + 1 < len(blocks) else None
            out.extend(self.render_block(block, width, next_kind))
        return out

    def render_block(self, block: Block, width: int, next_kind: Optional[str]) -> List[Line]:
        if block.kind == "space":
            return [[]]
        handler = {
            "heading": self._render_heading,
            "paragraph": self._render_paragraph,
            "code": self._render_code,
            "list": self._render_list,
            "table": self._render_table,
            "quote": self._render_quote,
            "hr": self._render_hr,
            "math": self._render_math,
        }.get(block.kind)
        if handler is None:
            return []
        lines = handler(block, width)
        # The reference pads after these blocks unless a blank line already follows,
        # and adds nothing at the end of the document.
        if (
            block.kind in ("heading", "code", "quote", "hr", "table")
            and next_kind is not None
            and next_kind != "space"
        ):
            if lines and lines[-1] != []:
                lines.append([])
        return lines

    # -- blocks

    def _style(self, text: str, style: Optional[Dict] = None, **kwargs) -> Segment:
        merged = dict(style or {})
        merged.update(kwargs)
        return (text, merged)

    def _render_heading(self, block: Block, width: int) -> List[Line]:
        style = {"fg": "mdHeading", "bold": True}
        if block.depth == 1:
            style["underline"] = True
        prefix = "#" * block.depth + " " if block.depth >= 3 else ""
        segments = self._style(prefix, **style) if prefix else None
        body = [self._style_text(segment, style) for segment in parse_inline(block.text)]
        line = [segments] + body if segments else body
        return self._wrap(line, width)

    def _base_style(self) -> Dict:
        """The style a caller asked for on top of the document: a thinking block renders
        its prose in the thinking colour and italic, and inline emphasis still wins."""
        style: Dict = {}
        if self.default_fg:
            style["fg"] = self.default_fg
        if self.default_italic:
            style["italic"] = True
        return style

    def _render_paragraph(self, block: Block, width: int) -> List[Line]:
        # Soft line breaks inside a paragraph stay breaks, as in the reference.
        base = self._base_style()
        lines: List[Line] = []
        for source_line in block.text.split("\n"):
            segments = parse_inline(source_line)
            if base:
                segments = [self._style_text(segment, base) for segment in segments]
            lines.extend(self._wrap(segments, width))
        return lines

    def _render_code(self, block: Block, width: int) -> List[Line]:
        lang = block.lang
        if lang and lang.split()[0].lower() == "mermaid" and self._mermaid is not None:
            rendered = self._mermaid(block.text, width)
            if rendered is not None:
                return list(rendered)
        lines: List[Line] = [[self._style(f"```{lang or ''}", {"fg": "mdCodeBlockBorder"})]]
        highlighted = None
        if self._highlight is not None:
            try:
                highlighted = self._highlight(block.text, lang)
            except Exception:
                highlighted = None
        if not highlighted:
            highlighted = [[(line, {"fg": "mdCodeBlock"})] for line in block.text.split("\n")]
        for line in highlighted:
            lines.append([self._style("  ", {"fg": "mdCodeBlock"})] + list(line))
        lines.append([self._style("```", {"fg": "mdCodeBlockBorder"})])
        return lines

    def _render_math(self, block: Block, width: int) -> List[Line]:
        rendered = self._latex(block.text) if self._latex is not None else None
        if rendered is None:
            return [[self._style(line, {"fg": self.default_fg})] for line in block.text.split("\n")]
        return [[self._style(line, {"fg": self.default_fg})] for line in rendered.split("\n")]

    def _render_hr(self, block: Block, width: int) -> List[Line]:
        return [[self._style("─" * min(width, 80), {"fg": "mdHr"})]]

    def _render_quote(self, block: Block, width: int) -> List[Line]:
        if width < 3:
            return [line for child in block.blocks for line in self.render_block(child, width, None)]
        content_width = width - 2
        inner: List[Line] = []
        for child in block.blocks:
            inner.extend(self.render_block(child, content_width, None))
        while inner and inner[-1] == []:
            inner.pop()
        lines: List[Line] = []
        for line in inner:
            for wrapped in self._wrap(line, content_width):
                styled = [self._restyle(segment, {"fg": "mdQuote", "italic": True}) for segment in wrapped]
                lines.append([self._style("│ ", {"fg": "mdQuoteBorder"})] + styled)
        return lines

    def _render_list(self, block: Block, width: int) -> List[Line]:
        return self._render_list_items(block, 0, width)

    def _render_list_items(self, block: Block, depth: int, width: int) -> List[Line]:
        lines: List[Line] = []
        indent = "    " * depth
        start = block.start
        last_index = len(block.items) - 1
        for index, item in enumerate(block.items):
            if block.ordered:
                bullet = f"{start + index}. "
            else:
                bullet = "- "
            marker_style = {"fg": "mdListBullet"}
            first_prefix = indent + bullet
            is_task = item["task"] is not None
            if is_task:
                first_prefix += "[x] " if item["checked"] else "[ ] "
            continuation = indent + " " * self.visible_width(bullet + ("[x] " if is_task else ""))
            item_width = max(1, width - self.visible_width(first_prefix))
            rendered_any = False
            for child in item["blocks"]:
                if child.kind == "list":
                    lines.extend(self._render_list_items(child, depth + 1, width))
                    rendered_any = True
                    continue
                for line in self.render_block(child, item_width, None):
                    for wrapped in self._wrap(line, item_width):
                        prefix = continuation if rendered_any else first_prefix
                        lines.append([self._style(prefix, **marker_style)] + wrapped)
                        rendered_any = True
            if not rendered_any:
                lines.append([self._style(first_prefix, **marker_style)])
            if block.loose and index != last_index:
                lines.append([])
        return lines

    def _render_table(self, block: Block, width: int) -> List[Line]:
        columns = len(block.header)
        if columns == 0:
            return []
        overhead = 3 * columns + 1
        available = width - overhead
        if available < columns:
            # Too narrow for a stable table: fall back to the source lines.
            source = "\n".join(
                ["| " + " | ".join(block.header) + " |"]
                + ["| " + " | ".join(row) + " |" for row in block.rows]
            )
            fallback: List[Line] = []
            for source_line in source.split("\n"):
                fallback.extend(self._wrap([self._style(source_line, {"fg": self.default_fg})], width))
            return fallback

        natural = [self.visible_width(cell) for cell in block.header]
        for row in block.rows:
            for column in range(columns):
                cell = row[column] if column < len(row) else ""
                natural[column] = max(natural[column], self.visible_width(cell))
        min_word = [max(1, min(_longest_word(cell), 30)) for cell in block.header]
        for row in block.rows:
            for column in range(columns):
                cell = row[column] if column < len(row) else ""
                min_word[column] = max(min_word[column], min(_longest_word(cell), 30))

        widths = _fit_columns(natural, min_word, available)
        def join_edges(left: str, middle: str, right: str) -> str:
            return left + middle.join("─" * column_width for column_width in widths) + right

        lines: List[Line] = [[self._style(join_edges("┌─", "─┬─", "─┐"), {"fg": "mdCodeBlockBorder"})]]

        border = {"fg": "mdCodeBlockBorder"}

        def data_row(row_lines: List[str], bold: bool) -> Line:
            parts: Line = []
            for column, cell in enumerate(row_lines):
                if column:
                    parts.append(self._style(" │ ", border))
                padding = " " * max(0, widths[column] - self.visible_width(cell))
                style = dict(border)
                if bold:
                    style = {"bold": True, "fg": self.default_fg}
                parts.append(self._style(cell + padding, style))
            return [self._style("│ ", border)] + parts + [self._style(" │", border)]

        lines: List[Line] = [[self._style(join_edges("┌─", "─┬─", "─┐"), border)]]
        header_cells = [self._wrap_cell(cell, widths[column]) for column, cell in enumerate(block.header)]
        for row_lines in _zip_rows(header_cells):
            lines.append(data_row(row_lines, True))
        lines.append([self._style(join_edges("├─", "─┼─", "─┤"), border)])
        for row_index, row in enumerate(block.rows):
            cells = [
                self._wrap_cell(row[column] if column < len(row) else "", widths[column]) for column in range(columns)
            ]
            for row_lines in _zip_rows(cells):
                lines.append(data_row(row_lines, False))
            if row_index != len(block.rows) - 1:
                lines.append([self._style(join_edges("├─", "─┼─", "─┤"), border)])
        lines.append([self._style(join_edges("└─", "─┴─", "─┘"), border)])
        return lines

    # -- helpers

    def _style_text(self, segment: Segment, inherited: Dict) -> Segment:
        text, style = segment
        merged = dict(inherited)
        merged.update(style)
        return (text, merged)

    def _restyle(self, segment: Segment, overrides: Dict) -> Segment:
        text, style = segment
        merged = dict(overrides)
        for key, value in style.items():
            merged.setdefault(key, value)
        return (text, merged)

    def _wrap(self, line: Line, width: int) -> List[Line]:
        """Word-wrap a segment line, keeping each segment's style.

        Wrapping runs over wrap units, not over segments: a unit is a word together with
        the whitespace after it. Wrapping per segment let punctuation that follows an
        inline code span open a line on its own, and let a segment's leading space widen
        the indent of the line it landed on.
        """
        flat = [(text, style) for text, style in line if text]
        if width <= 0 or not flat:
            return [flat]
        if sum(self.visible_width(text) for text, _ in flat) <= width:
            return [flat]
        units = _wrap_units(flat)
        out: List[Line] = []
        current: Line = []
        current_width = 0
        for text, style in units:
            for piece in _split_wrappable(text, self.visible_width, width):
                piece_width = self.visible_width(piece)
                if current and current_width + piece_width > width:
                    out.append(_rstrip_line(current))
                    current = []
                    current_width = 0
                current.append((piece, style))
                current_width += piece_width
        if current:
            out.append(_rstrip_line(current))
        return out or [[]]

    def _wrap_cell(self, text: str, width: int) -> List[str]:
        """A table cell as plain strings, wrapped to its column."""
        return ["".join(segment[0] for segment in line) for line in self._wrap(parse_inline(text), width)]


def _rstrip_line(line: Line) -> Line:
    """Drop the whitespace a wrap left at the end of a line; the frame pads it anyway."""
    if not line:
        return line
    text, style = line[-1]
    stripped = text.rstrip()
    if stripped == text:
        return line
    return line[:-1] + ([(stripped, style)] if stripped else [])


def _wrap_units(line: Line) -> List[Segment]:
    """Split a segment line into (word plus the whitespace after it, style) units.

    Whitespace attaches to the word before it, across segment boundaries too, so a comma
    that follows an inline code span stays with that span instead of opening a line.
    """
    units: List[Segment] = []
    for text, style in line:
        for piece in re.split(r"(\s+)", text):
            if not piece:
                continue
            if piece.isspace():
                if units:
                    previous, previous_style = units[-1]
                    units[-1] = (previous + piece, previous_style)
                else:
                    units.append((piece, style))
                continue
            units.append((piece, style))
    return units


def _longest_word(text: str) -> int:
    words = [word for word in text.split() if word]
    return max((len(word) for word in words), default=0)


def _fit_columns(natural: List[int], minimums: List[int], available: int) -> List[int]:
    """Column widths that fit `available`, growing each column toward its natural width."""
    columns = len(natural)
    if sum(natural) + 0 <= available + sum(minimums):
        return [max(natural[index], minimums[index]) for index in range(columns)]
    total_minimum = sum(minimums)
    if total_minimum > available:
        minimums = [1] * columns
        remaining = available - columns
        if remaining > 0:
            weights = [max(0, value - 1) for value in natural]
            total_weight = sum(weights)
            for index in range(columns):
                share = int(weights[index] / total_weight * remaining) if total_weight else 0
                minimums[index] += share
            leftover = remaining - sum(minimums) + columns
            index = 0
            while leftover > 0 and index < columns:
                minimums[index] += 1
                leftover -= 1
                index += 1
        total_minimum = sum(minimums)
    grow_potential = sum(max(0, natural[index] - minimums[index]) for index in range(columns))
    extra = max(0, available - total_minimum)
    widths = []
    for index in range(columns):
        delta = max(0, natural[index] - minimums[index])
        grow = int(delta / grow_potential * extra) if grow_potential else 0
        widths.append(minimums[index] + grow)
    remaining = available - sum(widths)
    while remaining > 0:
        grew = False
        for index in range(columns):
            if remaining <= 0:
                break
            if widths[index] < natural[index]:
                widths[index] += 1
                remaining -= 1
                grew = True
        if not grew:
            break
    return widths


def _zip_rows(cell_lines: List[List[str]]) -> List[List[str]]:
    height = max((len(lines) for lines in cell_lines), default=1) or 1
    return [[lines[index] if index < len(lines) else "" for lines in cell_lines] for index in range(height)]


def _split_wrappable_spans(text: str, visible_width, width: int) -> List[Tuple[str, int]]:
    """Like `_split_wrappable`, but each chunk carries the offset it starts at in `text`.

    The input editor needs the offsets to place the caret on the display row it belongs
    to, so the split cannot throw them away.
    """
    if visible_width(text) <= width:
        return [(text, 0)]
    spans: List[Tuple[str, int]] = []
    current = ""
    current_start = 0
    offset = 0
    for word in re.split(r"(\s+)", text):
        if not word:
            offset += len(word)
            continue
        word_start = offset
        offset += len(word)
        if visible_width(current + word) <= width:
            if not current:
                current_start = word_start
            current += word
            continue
        if current:
            spans.append((current, current_start))
            current = ""
        if visible_width(word) > width:
            while visible_width(word) > width:
                cut = _cut_at(word, width, visible_width)
                spans.append((word[:cut], word_start))
                word = word[cut:]
                word_start += cut
            current = word
            current_start = word_start
        else:
            current = word
            current_start = word_start
    if current:
        spans.append((current, current_start))
    return spans


def _split_wrappable(text: str, visible_width, width: int) -> List[str]:
    """Split text into chunks that fit `width`, breaking at spaces where possible."""
    return [piece for piece, _ in _split_wrappable_spans(text, visible_width, width)]


def _cut_at(text: str, width: int, visible_width) -> int:
    used = 0
    for index, char in enumerate(text):
        used += visible_width(char)
        if used > width:
            return index
    return len(text)