"""The input box: the completion menu, TAB completion, and vertical movement.

Up/down walk the completion menu when one is open and the editor otherwise; at the
first/last row the caret stays put (there is no history recall).
"""

import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace

from tau.tui.app import Editor, InteractiveApp


class CompletionTest(unittest.TestCase):
    """Drives the menu helpers on a stub app instead of a live session."""

    def setUp(self):
        self.cwd = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.cwd, True)
        previous = os.getcwd()
        os.chdir(self.cwd)
        self.addCleanup(lambda: os.chdir(previous))
        for name in ("alpha.txt", "alpha2.txt", "beta.txt"):
            open(os.path.join(self.cwd, name), "w").close()
        os.mkdir(os.path.join(self.cwd, "sub"))
        home = os.path.join(self.cwd, "home")
        os.mkdir(home)
        previous_home = os.environ.get("HOME")
        os.environ["HOME"] = home
        self.addCleanup(self._restore_home, previous_home)
        open(os.path.join(home, "gamma.txt"), "w").close()
        self.app = SimpleNamespace(
            editor=Editor(),
            session=SimpleNamespace(skills=[], extension_host=None),
            _slash_lock=False,
            _slash_menu=None,
            _slash_kind=None,
            _slash_selected=0,
        )
        for method in (
            "_update_slash_menu",
            "_word_before_caret",
            "_path_candidates",
            "_slash_command_list",
            "_fuzzy_matches",
            "_replace_word",
            "_complete_path",
            "_accept_slash",
        ):
            bound = getattr(InteractiveApp, method)
            setattr(self.app, method, lambda *args, bound=bound: bound(self.app, *args))
        self.app._mark_dirty = lambda: None

    @staticmethod
    def _restore_home(value):
        if value is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = value

    def type_into(self, text):
        self.app.editor.set_text(text)
        self.app._slash_lock = False

    def menu_for(self, text):
        self.type_into(text)
        self.app._update_slash_menu()
        return self.app._slash_kind, [name for name, _ in (self.app._slash_menu or [])]

    def press_tab(self, text):
        """The TAB branch of _handle_key: take the menu if one is open, else complete a path."""
        self.type_into(text)
        self.app._update_slash_menu()
        if self.app._slash_menu:
            self.app._accept_slash()
        else:
            self.app._complete_path()
        return self.app.editor.text(), self.app._slash_kind, self.app._slash_menu

    def test_a_slash_at_the_line_start_lists_commands(self):
        kind, names = self.menu_for("/")
        self.assertEqual(kind, "command")
        self.assertIn("/help", names)

    def test_a_bare_slash_mid_line_opens_nothing(self):
        self.assertEqual(self.menu_for("alpha /"), (None, []))

    def test_typing_a_path_prefix_does_not_open_the_menu(self):
        self.assertEqual(self.menu_for("cat ./al"), (None, []))
        self.assertEqual(self.menu_for(f"cat {self.cwd}/al"), (None, []))

    def test_tab_completes_a_unique_path(self):
        text, _, _ = self.press_tab("cat ./be")
        self.assertEqual(text, "cat ./beta.txt")

    def test_tab_opens_the_menu_when_several_paths_match(self):
        text, kind, menu = self.press_tab("cat ./al")
        self.assertEqual(text, "cat ./al")
        self.assertEqual(kind, "path")
        self.assertEqual([name for name, _ in menu], ["./alpha.txt", "./alpha2.txt"])

    def test_tab_keeps_the_tilde_prefix(self):
        text, _, _ = self.press_tab("cat ~/ga")
        self.assertEqual(text, "cat ~/gamma.txt")

    def test_tab_on_a_bare_word_completes_nothing(self):
        text, _, _ = self.press_tab("see alpha")
        self.assertEqual(text, "see alpha")

    def test_tab_completes_a_directory_with_a_trailing_slash(self):
        text, _, _ = self.press_tab("cd ./su")
        self.assertEqual(text, "cd ./sub/")

    def test_tab_after_a_command_completion_does_not_complete_again(self):
        self.type_into("/")
        self.app._update_slash_menu()
        self.app._slash_selected = 0
        self.app._accept_slash()
        self.assertEqual(self.app.editor.text(), "/help")
        self.app._update_slash_menu()
        self.assertIsNone(self.app._slash_menu)
        self.app._complete_path()
        self.assertEqual(self.app.editor.text(), "/help")


class VerticalMovementTest(unittest.TestCase):
    """Up/down on a stub app: the menu first, the editor second."""

    def setUp(self):
        self.app = SimpleNamespace(
            editor=Editor(),
            _slash_menu=None,
            _slash_selected=0,
        )

    def test_up_and_down_walk_the_wrapped_rows_of_one_line(self):
        self.app.editor.set_text("the quick brown fox jumps over the lazy dog")
        self.app.editor.wrap_width = 20
        self.app.editor.col = 45
        InteractiveApp._navigate_vertical(self.app, "up")
        self.assertEqual((self.app.editor.row, self.app.editor.col), (0, 25))
        InteractiveApp._navigate_vertical(self.app, "up")
        self.assertEqual((self.app.editor.row, self.app.editor.col), (0, 5))

    def test_up_at_the_first_row_does_nothing(self):
        self.app.editor.set_text("one line")
        self.app.editor.row = 0
        self.app.editor.col = 3
        InteractiveApp._navigate_vertical(self.app, "up")
        self.assertEqual(self.app.editor.text(), "one line")
        self.assertEqual((self.app.editor.row, self.app.editor.col), (0, 3))

    def test_down_at_the_last_row_does_nothing(self):
        self.app.editor.set_text("one\nline")
        self.app.editor.row = 1
        self.app.editor.col = 4
        InteractiveApp._navigate_vertical(self.app, "down")
        self.assertEqual(self.app.editor.text(), "one\nline")
        self.assertEqual((self.app.editor.row, self.app.editor.col), (1, 4))

    def test_down_moves_to_the_next_line_of_a_multi_line_entry(self):
        self.app.editor.set_text("one\ntwo\nthree")
        self.app.editor.row = 0
        self.app.editor.col = 0
        InteractiveApp._navigate_vertical(self.app, "down")
        self.assertEqual((self.app.editor.row, self.app.editor.col), (1, 0))

    def test_the_menu_takes_up_and_down_while_it_is_open(self):
        self.app.editor.set_text("/h")
        self.app._slash_menu = [("/help", ""), ("/history", "")]
        InteractiveApp._navigate_vertical(self.app, "down")
        self.assertEqual(self.app._slash_selected, 1)
        self.assertEqual(self.app.editor.row, 0)

if __name__ == "__main__":
    unittest.main()