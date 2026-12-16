"""Word wrap in the input box, and the caret's position once text wraps.

The editor stores logical lines with a (row, col) caret. Wrapping is a display concern,
so the box renders display rows and reports where the caret landed among them; the frame
writer uses that to place the cursor.
"""

import unittest
import re
from types import SimpleNamespace

from tau.tui.app import Editor, InteractiveApp
from tau.tui.markdown import _split_wrappable_spans
from tau.tui.theme import load_theme, visible_width as _visible_width

_ANSI = re.compile(r"\x1b\[[0-9;]*m|\x1b\]133;.\x07")


def strip_ansi(text):
    return _ANSI.sub("", text)


def wrap(text, width):
    return _split_wrappable_spans(text, _visible_width, width)


def box(lines, row, col, width=20, selection=None, rows=40, padding=0, hardware_cursor=False,
        scroll=0):
    """Render an editor box through the unbound method with a stub app."""
    editor = SimpleNamespace(
        lines=lines,
        row=row,
        col=col,
        has_selection=lambda: selection is not None,
        _sel_bounds=lambda: selection,
    )
    settings = SimpleNamespace(
        get_editor_padding_x=lambda: padding,
        show_hardware_cursor=lambda: hardware_cursor,
    )
    app = SimpleNamespace(
        theme=load_theme("dark"),
        editor=editor,
        session=SimpleNamespace(settings_manager=settings),
        terminal=SimpleNamespace(rows=rows),
        _running_flag=False,
        _compacting=False,
        _editor_scroll=scroll,
        _thinking_border_token=lambda: "text",
    )
    app._editor_padding_x = lambda width: InteractiveApp._editor_padding_x(app, width)
    rendered, caret_row, caret_col = InteractiveApp._render_editor(app, width)
    return rendered, caret_row, caret_col, app._editor_scroll


def content(rendered):
    # The box is a top border, the content rows, then the bottom border.
    return rendered[1:-1]

def render(editor, width=20, padding=0, rows=40):
    """Render a real Editor through the box; returns (rendered, caret_row, caret_col)."""
    app = SimpleNamespace(
        theme=load_theme("dark"),
        editor=editor,
        session=SimpleNamespace(settings_manager=SimpleNamespace(
            get_editor_padding_x=lambda: padding,
            show_hardware_cursor=lambda: False,
        )),
        terminal=SimpleNamespace(rows=rows),
        _running_flag=False,
        _compacting=False,
        _editor_scroll=0,
        _thinking_border_token=lambda: "text",
    )
    app._editor_padding_x = lambda width: InteractiveApp._editor_padding_x(app, width)
    rendered, caret_row, caret_col = InteractiveApp._render_editor(app, width)
    return rendered, caret_row, caret_col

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
    """The box is `width` columns wide; the content lays out at width - 1 so the caret
    always has a column of its own."""

    def test_a_line_that_fits_has_one_row(self):
        rendered, row, col, _ = box(["short line"], 0, 5)
        self.assertEqual(len(content(rendered)), 1)
        self.assertEqual((row, col), (0, 5))

    def test_the_caret_at_the_end_lands_on_the_last_row(self):
        text = "word " * 10 + "END"
        spans = wrap(text, 19)
        rendered, row, col, _ = box([text], 0, len(text))
        self.assertEqual(len(content(rendered)), len(spans))
        self.assertEqual((row, col), (len(spans) - 1, len(text) - spans[-1][1]))

    def test_the_caret_at_the_line_start_stays_on_the_first_row(self):
        text = "word " * 10 + "END"
        _, row, col, _ = box([text], 0, 0)
        self.assertEqual((row, col), (0, 0))

    def test_a_row_is_never_wider_than_the_caret_room_allows(self):
        # A line exactly as wide as the box still needs a second row.
        rendered, _, _, _ = box(["x" * 20], 0, 20)
        rows = content(rendered)
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(_visible_width(row) <= 19 for row in rows))

    def test_a_caret_at_a_row_break_sits_at_the_start_of_the_next_row(self):
        text = "word " * 10 + "END"
        second_start = wrap(text, 19)[1][1]
        self.assertEqual(box([text], 0, second_start - 1)[1:3], (0, second_start - 1))
        self.assertEqual(box([text], 0, second_start)[1:3], (1, 0))

    def test_each_logical_line_wraps_on_its_own(self):
        rendered, row, col, _ = box(["alpha", "word " * 8 + "END"], 1, 0)
        rows = content(rendered)
        self.assertEqual(len(rows), len(wrap("word " * 8 + "END", 19)) + 1)
        self.assertEqual(rows[0], "alpha")
        self.assertEqual((row, col), (1, 0))

    def test_a_selection_across_wrapped_rows_keeps_every_character(self):
        text = "word " * 10 + "END"
        # The caret sits on the second line, so the selected line carries no cursor block.
        rendered, _, _, _ = box([text, "tail"], 1, 0, selection=((0, 0), (0, len(text))))
        rows = content(rendered)
        self.assertEqual("".join(strip_ansi(row) for row in rows[:-1]), text)
        self.assertEqual(strip_ansi(rows[-1]), "tail")


class PaddingTest(unittest.TestCase):
    def test_content_is_indented_and_the_caret_follows(self):
        rendered, row, col, _ = box(["hello"], 0, 2, padding=2)
        self.assertEqual(strip_ansi(content(rendered)[0]), "  hello")
        self.assertEqual((row, col), (0, 4))

    def test_padding_is_clamped_so_both_sides_fit(self):
        # A padding of 3 in a 5-column box is clamped to 2, leaving one content column.
        rendered, _, _, _ = box(["hello"], 0, 0, width=5, padding=3)
        rows = content(rendered)
        self.assertEqual([strip_ansi(row) for row in rows], ["  h", "  e", "  l", "  l", "  o"])
    def test_padding_lets_the_text_use_the_full_content_width(self):
        # With padding the caret may sit in the padding, so the content is not narrowed.
        rendered, _, _, _ = box(["x" * 18], 0, 18, width=20, padding=1)
        self.assertEqual(len(content(rendered)), 1)


class HardwareCursorTest(unittest.TestCase):
    def test_the_drawn_cursor_is_skipped_when_the_terminal_cursor_is_used(self):
        with_cursor = content(box(["hello"], 0, 5)[0])[0]
        without = content(box(["hello"], 0, 5, hardware_cursor=True)[0])[0]
        self.assertIn("\x1b[7m", with_cursor)
        self.assertNotIn("\x1b[7m", without)
        self.assertEqual(strip_ansi(without), "hello")


class ScrollTest(unittest.TestCase):
    def many_lines(self, count):
        return [f"line {i}" for i in range(count)]

    def test_the_box_caps_its_height_and_reports_what_is_below(self):
        rendered, _, _, _ = box(self.many_lines(30), 0, 0, rows=40)
        rows = content(rendered)
        self.assertEqual(len(rows), 12)  # max(5, 40 * 3 // 10)
        self.assertIn("↓ 18 more", strip_ansi(rendered[-1]))

    def test_scrolling_to_the_caret_reports_what_is_above(self):
        _, row, _, scroll = box(self.many_lines(30), 20, 0, rows=40)
        self.assertEqual(scroll, 9)
        self.assertEqual(row, 11)
        self.assertIn("↑ 9 more", strip_ansi(content(box(self.many_lines(30), 20, 0, rows=40, scroll=9)[0][0])))

    def test_short_content_does_not_scroll(self):
        rendered, row, _, scroll = box(self.many_lines(3), 2, 0, rows=40)
        self.assertEqual(scroll, 0)
        self.assertEqual(len(content(rendered)), 3)
        self.assertNotIn("more", strip_ansi(rendered[0]))
        self.assertNotIn("more", strip_ansi(rendered[-1]))


class StickyColumnTest(unittest.TestCase):
    """Up/down over wrapped rows follow the reference's sticky-column rules: the visual
    column carries across rows, clamps to the target row's end when it is shorter, and
    the clamped-away column is restored by the next vertical move."""

    def editor_with(self, lines, row, col, wrap_width=12):
        ed = Editor()
        ed.lines = lines
        ed.row = row
        ed.col = col
        ed.wrap_width = wrap_width
        return ed

    def test_up_from_deep_in_a_wrapped_row_lands_on_the_previous_row(self):
        # "ab " / "cdefghijklmn" / "op" at width 12; the caret sits deep in the middle
        # row, where offset-preserving movement used to slide it along the same row.
        ed = self.editor_with(["ab cdefghijklmnop"], 0, 14)
        self.assertEqual(render(ed, width=13)[1:3], (1, 11))
        ed.move_up()
        self.assertEqual(render(ed, width=13)[1:3], (0, 2), "clamped to the 'ab ' row")

    def test_the_clamped_column_comes_back_on_the_next_vertical_move(self):
        ed = self.editor_with(["ab cdefghijklmnop"], 0, 14)
        ed.move_up()
        self.assertEqual((ed.row, ed.col), (0, 2))
        ed.move_down()
        self.assertEqual((ed.row, ed.col), (0, 14), "sticky column restored the offset")

    def test_down_into_a_short_row_stays_within_the_line(self):
        ed = self.editor_with(["ab cdefghijklmnop qr"], 0, 10)
        ed.move_down()
        self.assertEqual((ed.row, ed.col), (0, 20), "clamped to the line end, not past it")
        self.assertEqual(render(ed, width=13)[1:3], (2, 5), "caret sits on the last wrapped row")

    def test_a_horizontal_move_forgets_the_sticky_column(self):
        ed = self.editor_with(["ab cdefghijklmnop"], 0, 14)
        ed.move_up()  # clamps to col 2, remembers 14
        ed.move_right()
        self.assertIsNone(ed._preferred_visual_col)
        ed.move_down()
        self.assertEqual((ed.row, ed.col), (0, 15), "no sticky column left to restore")

    def test_typing_forgets_the_sticky_column(self):
        ed = self.editor_with(["ab cdefghijklmnop"], 0, 14)
        ed.move_up()
        self.assertEqual(ed._preferred_visual_col, 11)
        ed.insert("x")
        self.assertIsNone(ed._preferred_visual_col)

    def test_right_at_the_document_end_remembers_the_visual_column(self):
        ed = self.editor_with(["ab cdefghijklmnop qr"], 0, 20)
        ed.move_right()  # can't move; remembers visual col 5 within the 'op qr' row
        ed.move_up()
        self.assertEqual((ed.row, ed.col), (0, 8), "'cdefghijklmn' row plus visual col 5")

    def test_shifted_vertical_moves_select_over_wrapped_rows(self):
        ed = self.editor_with(["ab cdefghijklmnop"], 0, 14)
        ed.move_up(True)
        self.assertTrue(ed.has_selection())
        self.assertEqual(ed.selected_text(), " cdefghijklm")

    def test_without_a_rendered_width_movement_stays_on_logical_lines(self):
        ed = self.editor_with(["ab cdefghijklmnop", "xy"], 0, 14, wrap_width=0)
        ed.move_down()
        self.assertEqual((ed.row, ed.col), (1, 2), "col clamps to the short logical line")
        ed.move_up()
        self.assertEqual((ed.row, ed.col), (0, 14), "sticky column still applies to logical rows")

    def test_empty_lines_are_their_own_visual_rows(self):
        ed = self.editor_with(["ab cdefghijklmnop", ""], 1, 0)
        ed.move_up()
        self.assertEqual((ed.row, ed.col), (0, 15), "lands on the 'op' row start")


class VerticalMoveColumnTest(unittest.TestCase):
    """The reference's sticky-column decision table, row by row. P = a preferred column
    is set, S = the caret sits mid-source-row, T = the target row is shorter than the
    current visual column, U = the target row is shorter than the preferred column."""

    def setUp(self):
        self.ed = Editor()

    def move(self, current, source_max, target_max, preferred=None):
        self.ed._preferred_visual_col = preferred
        result = self.ed._vertical_move_column(current, source_max, target_max)
        return result, self.ed._preferred_visual_col

    def test_start_of_navigation_with_the_target_fitting_carries_the_column(self):
        # P=0, T=0
        self.assertEqual(self.move(3, 5, 10), (3, None))

    def test_start_of_navigation_into_a_shorter_target_clamps_and_remembers(self):
        # P=0, T=1
        self.assertEqual(self.move(8, 10, 5), (5, 8))

    def test_a_clamped_move_that_fits_the_preferred_column_restores_it(self):
        # P=1, S=0, T=0, U=0
        self.assertEqual(self.move(2, 2, 10, preferred=8), (8, None))

    def test_a_clamped_move_onto_an_even_shorter_target_keeps_the_preferred(self):
        # P=1, S=0, T=1 (and U=1)
        self.assertEqual(self.move(12, 12, 4, preferred=8), (4, 8))

    def test_a_clamped_move_onto_a_target_shorter_than_the_preferred_keeps_it(self):
        # P=1, S=0, T=0, U=1
        self.assertEqual(self.move(3, 3, 6, preferred=8), (6, 8))

    def test_a_mid_row_move_forgets_a_stale_preferred_column(self):
        # P=1, S=1, T=0
        self.assertEqual(self.move(4, 10, 10, preferred=8), (4, None))

    def test_a_mid_row_move_into_a_shorter_target_clamps_and_re_remembers(self):
        # P=1, S=1, T=1: the remembered column updates to the current one
        self.assertEqual(self.move(9, 10, 5, preferred=8), (5, 9))


if __name__ == "__main__":
    unittest.main()