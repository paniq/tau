"""The TUI editor: insertion, deletion, selection, motions, undo/redo, clipboard cuts."""

import unittest

from tau.tui.app import Editor


def typed(editor, text):
    """Type text key by key. Newlines need insert_newline, so multi-line buffers use
    set_text instead."""
    for char in text:
        editor.insert(char)
    return editor


def multiline(text):
    editor = Editor()
    editor.set_text(text)
    return editor


class InsertAndDeleteTest(unittest.TestCase):
    def test_insert_advances_the_cursor(self):
        editor = Editor()
        typed(editor, "abc")
        self.assertEqual(editor.text(), "abc")
        self.assertEqual((editor.row, editor.col), (0, 3))

    def test_backspace_and_delete_forward(self):
        editor = typed(Editor(), "abc")
        editor.backspace()
        self.assertEqual(editor.text(), "ab")
        editor.insert("c")
        editor.move_left()
        editor.move_left()
        editor.delete_forward()
        self.assertEqual(editor.text(), "ac")

    def test_newline_splits_the_line(self):
        editor = typed(Editor(), "abcd")
        editor.line_start()
        editor.move_right()
        editor.move_right()
        editor.insert_newline()
        self.assertEqual(editor.lines, ["ab", "cd"])
        self.assertEqual((editor.row, editor.col), (1, 0))

    def test_delete_word_left_stops_at_punctuation_boundaries(self):
        editor = typed(Editor(), "foo_bar baz")
        editor.delete_word_left()
        self.assertEqual(editor.text(), "foo_bar ")

    def test_set_text_replaces_everything_and_is_undoable(self):
        editor = typed(Editor(), "old")
        editor.set_text("two\nlines")
        self.assertEqual(editor.lines, ["two", "lines"])
        self.assertEqual((editor.row, editor.col), (1, 5))
        editor.undo()
        self.assertEqual(editor.text(), "old")

    def test_set_text_with_a_trailing_newline_ends_on_an_empty_line(self):
        editor = Editor()
        editor.set_text("abc\n")
        self.assertEqual(editor.lines, ["abc", ""])
        self.assertEqual(editor.row, 1)


class SelectionTest(unittest.TestCase):
    def test_select_all_covers_the_buffer(self):
        editor = typed(Editor(), "hello\nworld")
        editor.select_all()
        self.assertTrue(editor.has_selection())
        self.assertEqual(editor.selected_text(), "hello\nworld")

    def test_shifted_movement_extends_the_selection(self):
        editor = typed(Editor(), "abcdef")
        editor.line_start()
        editor.move_right(True)
        editor.move_right(True)
        self.assertEqual(editor.selected_text(), "ab")

    def test_delete_selection_returns_the_text(self):
        editor = typed(Editor(), "abcdef")
        editor.line_start()
        editor.move_right(True)
        editor.move_right(True)
        removed = editor.delete_selection()
        self.assertEqual(removed, "ab")
        self.assertEqual(editor.text(), "cdef")

    def test_insert_replaces_the_selection(self):
        editor = typed(Editor(), "abcdef")
        editor.select_all()
        editor.insert("Z")
        self.assertEqual(editor.text(), "Z")


class MotionTest(unittest.TestCase):
    def setUp(self):
        self.editor = multiline("first line\nsecond line\nthird")

    def test_vertical_moves_clamp_to_the_buffer(self):
        self.editor.doc_start()
        self.editor.move_up()
        self.assertEqual(self.editor.row, 0)
        self.editor.doc_end()
        self.editor.move_down()
        self.assertEqual(self.editor.row, 2)

    def test_word_motions(self):
        self.editor.doc_start()
        self.editor.word_right()
        self.assertEqual(self.editor.col, 5, "stops after 'first'")
        self.editor.word_left()
        self.assertEqual(self.editor.col, 0)

    def test_line_and_doc_extremes(self):
        self.editor.doc_end()
        self.editor.line_start()
        self.assertEqual((self.editor.row, self.editor.col), (2, 0))
        self.editor.line_end()
        self.assertEqual(self.editor.col, 5)
        self.editor.doc_start()
        self.assertEqual((self.editor.row, self.editor.col), (0, 0))

    def test_smart_home_toggles_between_indent_and_start(self):
        editor = typed(Editor(), "    indented")
        editor.line_end()
        editor.smart_home()
        self.assertEqual(editor.col, 4)
        editor.smart_home()
        self.assertEqual(editor.col, 0)


class LineOperationTest(unittest.TestCase):
    def test_cut_line_and_paste(self):
        editor = multiline("one\ntwo\nthree")
        editor.doc_start()
        editor.move_down()
        editor.cut_line()
        self.assertEqual(editor.lines, ["one", "three"])
        editor.paste()
        # The clipboard holds the line's text, not its newline, so it splices inline.
        self.assertEqual(editor.lines, ["one", "twothree"])

    def test_pasting_one_line_does_not_duplicate_it(self):
        editor = multiline("abc")
        editor.paste("X")
        self.assertEqual(editor.lines, ["abcX"])
        self.assertEqual(editor.col, 4)

        editor = multiline("abc")
        editor.line_start()
        editor.paste("XY")
        self.assertEqual(editor.lines, ["XYabc"])

    def test_pasting_several_lines_splits_the_cursor_line(self):
        editor = multiline("one")
        editor.paste("a\nb\nc")
        self.assertEqual(editor.lines, ["onea", "b", "c"])
        self.assertEqual((editor.row, editor.col), (2, 1))

    def test_move_line_up_and_down(self):
        editor = multiline("one\ntwo\nthree")
        editor.doc_start()
        editor.move_line_down()
        self.assertEqual(editor.lines, ["two", "one", "three"])
        self.assertEqual(editor.row, 1)
        editor.move_line_up()
        self.assertEqual(editor.lines, ["one", "two", "three"])
        self.assertEqual(editor.row, 0)


class UndoRedoTest(unittest.TestCase):
    def test_undo_and_redo_walk_the_history(self):
        editor = Editor()
        typed(editor, "abc")
        self.assertEqual(editor.text(), "abc")
        editor.backspace()
        self.assertEqual(editor.text(), "ab")
        editor.undo()
        self.assertEqual(editor.text(), "abc")
        editor.undo()
        self.assertEqual(editor.text(), "ab", "one undo step per keystroke")
        editor.redo()
        self.assertEqual(editor.text(), "abc")

    def test_a_new_edit_clears_the_redo_stack(self):
        editor = typed(Editor(), "abc")
        editor.undo()
        self.assertEqual(editor.text(), "ab")
        editor.insert("Z")
        self.assertEqual(editor.text(), "abZ")
        editor.redo()
        self.assertEqual(editor.text(), "abZ", "the undone keystroke is gone")

    def test_undo_is_capped(self):
        editor = Editor()
        for _ in range(250):
            editor.insert("x")
        self.assertLessEqual(len(editor._undo), 200)


if __name__ == "__main__":
    unittest.main()