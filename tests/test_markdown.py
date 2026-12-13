"""Markdown parsing and rendering for the transcript.

The expectations are the shapes tau-node renders, captured through a PTY with the same
session file fed to both builds.
"""

import unittest

from tau.tui.markdown import MarkdownRenderer, parse_blocks, parse_inline
from tau.tui.theme import load_theme, visible_width


def plain(lines):
    return ["".join(segment[0] for segment in line) for line in lines]


def render(text, width=60):
    renderer = MarkdownRenderer(load_theme("dark"), visible_width, default_fg="text")
    return plain(renderer.render(text, width))


class BlockParsingTest(unittest.TestCase):
    def kinds(self, text):
        return [block.kind for block in parse_blocks(text)]

    def test_blank_runs_collapse_to_one_space_block(self):
        self.assertEqual(self.kinds("a\n\n\n\nb"), ["paragraph", "space", "paragraph"])

    def test_a_trailing_blank_line_is_dropped(self):
        self.assertEqual(self.kinds("text\n\n"), ["paragraph"])

    def test_headings_and_rules(self):
        self.assertEqual(self.kinds("# One\n## Two\n\n---\n"), ["heading", "heading", "space", "hr"])

    def test_fenced_code_keeps_its_language(self):
        blocks = parse_blocks("```python\nx = 1\n```")
        self.assertEqual(blocks[0].kind, "code")
        self.assertEqual(blocks[0].lang, "python")
        self.assertEqual(blocks[0].text, "x = 1")

    def test_an_unclosed_fence_runs_to_the_end(self):
        blocks = parse_blocks("```\nx = 1")
        self.assertEqual(blocks[0].kind, "code")
        self.assertEqual(blocks[0].text, "x = 1")

    def test_tables_need_a_delimiter_row(self):
        self.assertEqual(self.kinds("| a | b |\n| --- | --- |\n| 1 | 2 |"), ["table"])
        # Without a delimiter row the pipes are just text.
        self.assertEqual(self.kinds("| a | b |\n| 1 | 2 |"), ["paragraph"])

    def test_a_table_switches_alignment(self):
        block = parse_blocks("| a | b |\n|:---|---:|\n| 1 | 2 |")[0]
        self.assertEqual(block.alignments, ["left", "right"])

    def test_blockquotes_are_collected(self):
        blocks = parse_blocks("> one\n> two\n\ntext")
        self.assertEqual(blocks[0].kind, "quote")
        self.assertEqual([child.kind for child in blocks[0].blocks], ["paragraph"])

    def test_display_math(self):
        blocks = parse_blocks("$$\nx^2\n$$")
        self.assertEqual(blocks[0].kind, "math")
        self.assertEqual(blocks[0].text, "x^2")

    def test_html_comments_are_removed(self):
        self.assertEqual(self.kinds("a <!-- hidden --> b"), ["paragraph"])

    def test_a_nested_list_belongs_to_its_parent_item(self):
        blocks = parse_blocks("- one\n  - nested\n")
        item = blocks[0].items[0]
        self.assertEqual(item["text"], "one")
        self.assertEqual([child.kind for child in item["blocks"]], ["paragraph", "list"])

    def test_ordered_and_unordered_lists_are_separate(self):
        blocks = parse_blocks("- a\n\n1. b\n")
        self.assertEqual([block.ordered for block in blocks if block.kind == "list"], [False, True])

    def test_an_ordered_list_keeps_its_start_number(self):
        block = parse_blocks("3. c\n4. d\n")[0]
        self.assertTrue(block.ordered)
        self.assertEqual(block.start, 3)

    def test_task_list_items_are_flagged(self):
        items = parse_blocks("- [ ] todo\n- [x] done\n")[0].items
        self.assertEqual([(item["task"], item["checked"]) for item in items], [(False, False), (True, True)])
        self.assertEqual([item["text"] for item in items], ["todo", "done"])

    def test_a_blank_line_between_items_makes_the_list_loose(self):
        self.assertTrue(parse_blocks("- a\n\n- b\n")[0].loose)

    def test_a_trailing_blank_does_not_make_a_list_loose(self):
        self.assertFalse(parse_blocks("- a\n- b\n\n| x |\n| --- |\n")[0].loose)


class InlineParsingTest(unittest.TestCase):
    def texts(self, segments):
        return [(text, style) for text, style in segments]

    def test_bold_italic_code_and_strikethrough(self):
        styles = {text: sorted(style) for text, style in parse_inline("**b** *i* `c` ~~s~~")}
        self.assertEqual(styles["b"], ["bold"])
        self.assertEqual(styles["i"], ["italic"])
        self.assertEqual(styles["c"], ["code"])
        self.assertEqual(styles["s"], ["strikethrough"])

    def test_links_keep_their_url(self):
        segments = parse_inline("see [docs](https://example.com/a) now")
        link = next(style for _, style in segments if style.get("link"))
        self.assertEqual(link["link"], "https://example.com/a")

    def test_autolinks(self):
        segments = parse_inline("visit https://example.com/x.")
        self.assertTrue(any(style.get("link") == "https://example.com/x" for _, style in segments))

    def test_inline_math_is_marked(self):
        segments = parse_inline("area is $x^2$ here")
        self.assertIn("x^2", [style.get("math") for _, style in segments])

    def test_plain_text_is_one_segment(self):
        self.assertEqual(parse_inline("nothing special"), [("nothing special", {})])


class RenderingTest(unittest.TestCase):
    def test_headings_drop_their_marks(self):
        self.assertEqual(render("# Heading")[0], "Heading")

    def test_a_heading_levels_at_three_keep_their_hashes(self):
        self.assertEqual(render("### Deep")[0], "### Deep")

    def test_paragraphs_are_separated_by_a_blank_line(self):
        self.assertEqual(render("one\n\ntwo"), ["one", "", "two"])

    def test_nested_lists_indent_by_four(self):
        self.assertEqual(render("- one\n  - two\n    - three"), ["- one", "    - two", "        - three"])

    def test_ordered_lists_renumber_from_the_start(self):
        self.assertEqual(render("5. a\n6. b"), ["5. a", "6. b"])

    def test_code_blocks_keep_their_fences_and_indent_the_body(self):
        lines = render("```python\nx = 1\n```")
        self.assertEqual(lines[0], "```python")
        self.assertEqual(lines[1], "  x = 1")
        self.assertEqual(lines[2], "```")

    def test_tables_draw_borders(self):
        lines = render("| Name | Value |\n| --- | --- |\n| alpha | 1 |")
        self.assertEqual(lines[0], "┌───────┬───────┐")
        self.assertEqual(lines[1], "│ Name  │ Value │")
        self.assertEqual(lines[2], "├───────┼───────┤")
        self.assertEqual(lines[3], "│ alpha │ 1     │")
        self.assertEqual(lines[4], "└───────┴───────┘")

    def test_a_table_that_cannot_fit_falls_back_to_source(self):
        # Two columns need 3*2+1 = 7 columns of border overhead; below that the source wins.
        lines = render("| a long header | another |\n| --- | --- |\n| 1 | 2 |", width=6)
        self.assertTrue(any("|" in line for line in lines))
        self.assertNotIn("┌", "".join(lines))

    def test_a_squeezed_table_still_draws(self):
        lines = render("| a long header | another |\n| --- | --- |\n| 1 | 2 |", width=12)
        self.assertIn("┌", lines[0])
        for line in lines:
            self.assertLessEqual(visible_width(line), 12)

    def test_blockquotes_get_a_left_border(self):
        self.assertEqual(render("> quoted"), ["│ quoted"])

    def test_horizontal_rules_span_the_line(self):
        self.assertEqual(render("---", width=20), ["─" * 20])

    def test_long_paragraphs_wrap(self):
        lines = render("word " * 40, width=20)
        self.assertGreater(len(lines), 1)
        for line in lines:
            self.assertLessEqual(visible_width(line), 20)

    def test_a_word_longer_than_the_line_is_split(self):
        lines = render("x" * 50, width=10)
        self.assertTrue(all(visible_width(line) <= 10 for line in lines))

    def test_soft_line_breaks_stay_breaks(self):
        self.assertEqual(render("one\ntwo"), ["one", "two"])

    def test_no_line_exceeds_the_width(self):
        text = "# Title\n\npara with **bold** and a [link](https://example.com)\n\n- item\n- another item\n\n```\ncode\n```\n"
        for line in render(text, width=30):
            self.assertLessEqual(visible_width(line), 30)

    def test_highlight_and_mermaid_callbacks_receive_the_block(self):
        seen = {}

        def highlight(code, lang):
            seen["highlight"] = (code, lang)
            return None

        def mermaid(source, width):
            seen["mermaid"] = (source, width)
            return [[("graph", {"fg": "text"})]]

        renderer = MarkdownRenderer(
            load_theme("dark"), visible_width, highlight=highlight, mermaid=mermaid, default_fg="text"
        )
        lines = plain(renderer.render("```mermaid\ngraph TD\n```\n\n```py\nx=1\n```", 40))
        self.assertEqual(lines[0], "graph")
        self.assertEqual(seen["mermaid"][0], "graph TD")
        # The mermaid block lost its fences; the ordinary one still went through highlight.
        self.assertNotIn("```mermaid", lines)
        self.assertEqual(seen["highlight"], ("x=1", "py"))


class WrapFlowTest(unittest.TestCase):
    """Wrapping runs over words, not over markdown segments.

    A segment boundary is not a break opportunity: punctuation that follows an inline
    code span belongs to the word before it, and a segment's leading space must not widen
    the indent of the line it lands on.
    """

    def test_punctuation_after_a_code_span_stays_with_it(self):
        text = ("see `datafile.json`, plus modules for editing, places, tables, and a "
                "workspace that goes on for a while")
        for line in render(text, width=46):
            self.assertFalse(line.startswith(","), line)
            self.assertFalse(line.startswith("."), line)

    def test_a_segment_starting_with_a_space_does_not_open_a_line(self):
        text = ("an `initial check-in` of it that lives at tukan and looks like a viewer "
                "with several words after the code span")
        lines = render(text, width=46)
        self.assertGreater(len(lines), 1)
        for line in lines[1:]:
            self.assertFalse(line.startswith(" "), line)

    def test_no_line_carries_a_trailing_space(self):
        text = "a `cli.py`, `viewer.html`, `viewer.js` and `globals.d.ts` in one list that wraps"
        for line in render(text, width=46):
            self.assertEqual(line, line.rstrip(), repr(line))

    def test_list_continuations_share_one_indent(self):
        text = ("1. A new subject, `tukan` that is an initial check-in of it and lives at "
                "tukan and looks like a viewer with `cli.py` in it\n"
                "2. Second item that is long enough to wrap around as well please yes")
        lines = render(text, width=60)
        first = next(index for index, line in enumerate(lines) if line.startswith("1."))
        second = next(index for index, line in enumerate(lines) if line.startswith("2."))
        indents = {len(line) - len(line.lstrip()) for line in lines[first + 1:second]}
        self.assertEqual(len(indents), 1, lines)


if __name__ == "__main__":
    unittest.main()