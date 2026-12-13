"""Word wrap in the input box, and the caret's position once text wraps.

The editor stores logical lines with a (row, col) caret. Wrapping is a display concern,
so the box renders display rows and reports where the caret landed among them; the frame
writer uses that to place the cursor.
"""

import unittest
import re
from types import SimpleNamespace

from tau.tui.app import InteractiveApp
from tau.tui.markdown import _split_wrappable_spans
from tau.tui.theme import load_theme, visible_width as _visible_width

_ANSI = re.compile(r"\x1b\[[0-9;]*m|\x1b\]133;.\x07")


def strip_ansi(text):
    return _ANSI.sub("", text)


def wrap(text, width):
    return _split_wrappable_spans(text, _visible_width, width)


def box(lines, row, col, width=20, selection=None):
    """Render an editor box through the unbound method with a stub app."""
    editor = SimpleNamespace(
        lines=lines,
        row=row,
        col=col,
        has_selection=lambda: selection is not None,
        _sel_bounds=lambda: selection,
    )
    app = SimpleNamespace(
        theme=load_theme("dark"),
        editor=editor,
        _running_flag=False,
        _compacting=False,
        _thinking_border_token=lambda: "text",
    )
    rendered, caret_row, caret_col = InteractiveApp._render_editor(app, width)
    return rendered, caret_row, caret_col


def content(rendered):
    # The box is a top border, the content rows, then the bottom border.
    return rendered[1:-1]


class SpanTest(unittest.TestCase):
    def test_spans_reconstruct_the_line(self):
        text = "the quick brown fox jumps over the lazy dog and keeps going"
        for width in (7, 10, 13, 200):
            spans = wrap(text, width)
            self.assertEqual("".join(piece for piece, _ in spans), text)
            self.assertEqual([start for _, start in spans], sorted({start for _, start in spans}))
            self.assertTrue(all(_visible_width(piece) <= max(1, width) for piece, _ in spans))

    def test_a_word_longer_than_the_box_is_cut(self):
        spans = wrap("x" * 25, 10)
        self.assertEqual([_visible_width(piece) for piece, _ in spans], [10, 10, 5])

    def test_a_short_line_is_one_span(self):
        self.assertEqual(wrap("hello", 20), [("hello", 0)])


class CaretPositionTest(unittest.TestCase):
    def test_a_line_that_fits_has_one_row(self):
        rendered, row, col = box(["short line"], 0, 5)
        self.assertEqual(len(content(rendered)), 1)
        self.assertEqual((row, col), (0, 5))

    def test_the_caret_at_the_end_lands_on_the_last_row(self):
        text = "word " * 10 + "END"
        spans = wrap(text, 20)
        rendered, row, col = box([text], 0, len(text))
        self.assertEqual(len(content(rendered)), len(spans))
        self.assertEqual((row, col), (len(spans) - 1, len(text) - spans[-1][1]))

    def test_the_caret_at_the_line_start_stays_on_the_first_row(self):
        text = "word " * 10 + "END"
        _, row, col = box([text], 0, 0)
        self.assertEqual((row, col), (0, 0))

    def test_a_caret_at_a_row_break_sits_at_the_start_of_the_next_row(self):
        # Rows hold four "word " tokens each, so column 20 opens the second row.
        text = "word " * 10 + "END"
        self.assertEqual(box([text], 0, 19)[1:], (0, 19))
        self.assertEqual(box([text], 0, 20)[1:], (1, 0))
        self.assertEqual(box([text], 0, len(text) - 1)[1], 2)

    def test_each_logical_line_wraps_on_its_own(self):
        rendered, row, col = box(["alpha", "word " * 8 + "END"], 1, 0)
        rows = content(rendered)
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0], "alpha")
        self.assertEqual((row, col), (1, 0))
    def test_a_selection_across_wrapped_rows_keeps_every_character(self):
        text = "word " * 10 + "END"
        # The caret sits on the second line, so the selected line carries no cursor block.
        rendered, _, _ = box([text, "tail"], 1, 0, selection=((0, 0), (0, len(text))))
        rows = content(rendered)
        self.assertEqual("".join(strip_ansi(row) for row in rows[:3]), text)
        self.assertEqual(strip_ansi(rows[3]), "tail")


if __name__ == "__main__":
    unittest.main()