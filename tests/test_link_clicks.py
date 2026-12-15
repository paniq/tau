"""OSC 8 link rendering and click-to-open.

The TUI captures the mouse (1000/1002/1003/1006), so the terminal never sees
clicks itself: a press on a link must arm it, a release without dragging must
open it, and a drag must fall back to selection. Markdown links must also go
out as the URL they carry — not through the file-path link helper.
"""

import unittest
from types import SimpleNamespace

from tau.coding_agent import open_browser as open_browser_mod
from tau.tui.app import InteractiveApp, TranscriptRenderer, _osc8_link_at_column
from tau.tui.theme import load_theme

LINK_LINE = "\x1b]8;;https://example.com/docs\x07docs\x1b]8;;\x07"


def stub_app():
    """An InteractiveApp with a session stub; quietStartup hides the startup header."""
    session = SimpleNamespace(
        subscribe=lambda handler: None,
        settings_manager=SimpleNamespace(get=lambda key: True),
        cwd="/tmp",
    )
    return InteractiveApp(session)


class Osc8HitTestTest(unittest.TestCase):
    def test_columns_inside_the_link_text_hit_the_url(self):
        self.assertEqual(_osc8_link_at_column(LINK_LINE, 0), "https://example.com/docs")
        self.assertEqual(_osc8_link_at_column(LINK_LINE, 3), "https://example.com/docs")

    def test_columns_outside_the_link_miss(self):
        self.assertIsNone(_osc8_link_at_column(LINK_LINE, 4))
        self.assertIsNone(_osc8_link_at_column(LINK_LINE, 99))
        self.assertIsNone(_osc8_link_at_column("plain text here", 2))

    def test_style_sequences_between_link_and_text_do_not_count_as_cells(self):
        line = "\x1b]8;;mailto:a@b.c\x07\x1b[1;38;2;1;2;3mmail\x1b]8;;\x07 tail"
        self.assertEqual(_osc8_link_at_column(line, 3), "mailto:a@b.c")
        self.assertIsNone(_osc8_link_at_column(line, 4))

    def test_empty_url_closes_the_link(self):
        line = "\x1b]8;;https://x.dev\x07link\x1b]8;;\x07 after"
        self.assertEqual(_osc8_link_at_column(line, 1), "https://x.dev")
        self.assertIsNone(_osc8_link_at_column(line, 5))


class MarkdownLinkUrlTest(unittest.TestCase):
    def test_markdown_links_carry_their_url_verbatim(self):
        renderer = TranscriptRenderer(load_theme("dark"))
        out = renderer._markdown_link("docs", "https://example.com/x")
        self.assertIn("\x1b]8;;https://example.com/x\x07", out)
        self.assertNotIn("file://", out)


class LinkClickTest(unittest.TestCase):
    def setUp(self):
        self.app = stub_app()
        self.app._last_th = 1
        self.app._last_start = 0
        self.app._last_frame = [LINK_LINE]
        self.opened = []
        import tau.tui.app as app_module

        original = app_module.open_browser
        app_module.open_browser = self.opened.append
        self.addCleanup(lambda: setattr(app_module, "open_browser", original))

    def test_click_without_drag_opens_the_url_and_drops_the_selection(self):
        self.app._handle_key("mouse_press", {"button": 0, "row": 1, "col": 2})
        self.app._handle_key("mouse_release", {"button": 0, "row": 1, "col": 2})
        self.assertEqual(self.opened, ["https://example.com/docs"])
        self.assertIsNone(self.app._mouse_sel)

    def test_drag_disarms_the_link(self):
        self.app._handle_key("mouse_press", {"button": 0, "row": 1, "col": 2})
        self.app._handle_key("mouse_motion", {"button": 0, "row": 1, "col": 3})
        self.app._handle_key("mouse_release", {"button": 0, "row": 1, "col": 3})
        self.assertEqual(self.opened, [])

    def test_press_on_plain_text_does_not_arm_a_url(self):
        self.app._last_frame = ["plain text here"]
        self.app._handle_key("mouse_press", {"button": 0, "row": 1, "col": 2})
        self.app._handle_key("mouse_release", {"button": 0, "row": 1, "col": 2})
        self.assertEqual(self.opened, [])

    def test_link_click_does_not_toggle_a_thinking_block(self):
        self.app.renderer._meta = {0: {"kind": "thinking", "msg": 0, "run": 0}}
        self.app._handle_key("mouse_press", {"button": 0, "row": 1, "col": 2})
        self.assertEqual(self.app.renderer._thinking_overrides, {})


class OpenBrowserTest(unittest.TestCase):
    def test_no_shell_and_no_crash_when_the_launcher_is_missing(self):
        calls = []
        original = open_browser_mod.subprocess.Popen

        class FakePopen:
            def __init__(self, cmd, **kwargs):
                calls.append((cmd, kwargs))
                if cmd[0] == "xdg-open":
                    raise OSError("no xdg-open")

        open_browser_mod.subprocess.Popen = FakePopen
        self.addCleanup(lambda: setattr(open_browser_mod.subprocess, "Popen", original))

        open_browser_mod.open_browser("https://example.com")  # must not raise
        open_browser_mod.open_browser("https://example.com/&(calc)")
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(isinstance(cmd, list) for cmd, _ in calls))
        self.assertTrue(all("shell" not in kwargs for _, kwargs in calls))


if __name__ == "__main__":
    unittest.main()