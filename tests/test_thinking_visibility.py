"""Thinking-block visibility: the hide setting, and click-to-expand line metadata.

The renderer keeps one metadata entry per transcript line so a mouse click on a
"Thinking..." label can find the block behind it. Two invariants live here: the metadata
is rebuilt with every render, and a settings change that alters transcript content marks
the transcript for a rebuild instead of only waking the render loop.
"""

import os
import re
import tempfile
import unittest
from types import SimpleNamespace

from tau.ai.types import AssistantMessage, TextContent, ThinkingContent, ToolCall
from tau.coding_agent.settings import SettingsManager
from tau.tui.app import InteractiveApp, TranscriptRenderer
from tau.tui.theme import load_theme

ANSI = re.compile(r"\x1b\[[0-9;]*m|\x1b\]133;.\x07")


def plain(lines):
    return [ANSI.sub("", line) for line in lines]


def session_messages(tool_result=None):
    """A user turn, an assistant turn with a thinking block and a tool call, and the
    tool result for that call (optional, so the transcript can change shape)."""
    messages = [
        {"role": "user", "content": "look around"},
        AssistantMessage(
            content=[ThinkingContent(thinking="Let me list the directory."), ToolCall(
                id="c1", name="bash", arguments={"command": "ls"})],
            stop_reason="toolUse",
        ),
    ]
    if tool_result is not None:
        messages.append({"role": "toolResult", "toolCallId": "c1",
                         "content": [{"type": "text", "text": tool_result}]})
    return messages


class MetaAlignmentTest(unittest.TestCase):
    def setUp(self):
        self.renderer = TranscriptRenderer(load_theme("dark"), show_thinking=False)

    def thinking_line(self, lines):
        for index, line in enumerate(plain(lines)):
            if "Thinking..." in line:
                return index
        return None

    def test_meta_covers_every_transcript_line(self):
        lines = self.renderer.render_messages(session_messages(), 80, False)
        self.assertEqual(len(self.renderer._meta), len(lines))
        self.assertEqual(self.thinking_line(lines), 4)
        self.assertEqual(self.renderer._meta[4], {"kind": "thinking", "msg": 1, "run": 0})

    def test_repeated_renders_do_not_accumulate_meta(self):
        messages = session_messages()
        for _ in range(4):
            self.renderer.render_messages(messages, 80, False)
        self.assertEqual(len(self.renderer._meta), len(self.renderer.render_messages(messages, 80, False)))

    def test_meta_describes_the_latest_transcript(self):
        # The transcript grows during a session: a thinking block that arrives after the
        # first render sits past the end of any metadata kept from that render, so a click
        # on its label would find nothing.
        earlier = session_messages("total 0\n")
        self.renderer.render_messages(earlier, 80, False)
        later = earlier + [
            AssistantMessage(
                content=[ThinkingContent(thinking="Now the second thought."), ToolCall(
                    id="c2", name="read", arguments={"path": "a.txt"})],
                stop_reason="toolUse",
            ),
        ]
        shorter = len(plain(self.renderer.render_messages(earlier, 80, False)))
        lines = self.renderer.render_messages(later, 80, False)
        index = [i for i, line in enumerate(plain(lines)) if "Thinking..." in line][-1]
        self.assertGreater(index, shorter)
        self.assertEqual(self.renderer._meta[index], {"kind": "thinking", "msg": 3, "run": 0})


class ThinkingSettingMigrationTest(unittest.TestCase):
    """`hideThinkingBlock` became `showThinkingBlock`; an existing file keeps its meaning."""

    def load(self, contents):
        handle, path = tempfile.mkstemp(suffix=".json")
        os.close(handle)
        with open(path, "w", encoding="utf-8") as stream:
            stream.write(contents)
        self.addCleanup(os.unlink, path)
        return SettingsManager(path)

    def test_the_old_key_inverts_into_the_new_one(self):
        settings = self.load('{"hideThinkingBlock": true}')
        self.assertFalse(settings.show_thinking_block())
        self.assertNotIn("hideThinkingBlock", settings.raw)

    def test_hiding_nothing_shows_thinking(self):
        self.assertTrue(self.load('{"hideThinkingBlock": false}').show_thinking_block())

    def test_thinking_shows_by_default(self):
        self.assertTrue(self.load("{}").show_thinking_block())
        self.assertTrue(self.load("{ not json").show_thinking_block())

    def test_the_new_key_wins_when_both_are_present(self):
        settings = self.load('{"hideThinkingBlock": true, "showThinkingBlock": true}')
        self.assertTrue(settings.show_thinking_block())


class ShowThinkingSettingTest(unittest.TestCase):
    def setUp(self):
        handle, self.path = tempfile.mkstemp(suffix=".json")
        os.close(handle)
        with open(self.path, "w", encoding="utf-8") as stream:
            stream.write('{"showThinkingBlock": true}')
        self.settings = SettingsManager(self.path)
        self.app = SimpleNamespace(
            session=SimpleNamespace(settings_manager=self.settings),
            renderer=TranscriptRenderer(load_theme("dark")),
            show_thinking=True,
            _transcript_stale=False,
            dirty=0,
        )
        self.app._mark_dirty = lambda: setattr(self.app, "dirty", self.app.dirty + 1)
        self.app.renderer._thinking_overrides[(1, 0)] = True

    def tearDown(self):
        os.unlink(self.path)

    def toggle(self):
        InteractiveApp._settings_action(self.app, "showThinking")

    def test_toggle_persists_and_reaches_the_renderer(self):
        self.toggle()
        self.assertFalse(self.settings.get("showThinkingBlock"))
        self.assertFalse(self.app.renderer.show_thinking)
        self.assertEqual(self.settings.show_thinking_block(), False)

    def test_toggle_marks_the_transcript_for_a_rebuild(self):
        self.toggle()
        self.assertTrue(self.app._transcript_stale)
        self.assertEqual(self.app.dirty, 1)

    def test_toggle_clears_per_run_overrides(self):
        self.toggle()
        self.assertEqual(self.app.renderer._thinking_overrides, {})


class ThinkingRenderTest(unittest.TestCase):
    def test_hidden_run_renders_one_label_per_block(self):
        renderer = TranscriptRenderer(load_theme("dark"), show_thinking=False)
        lines = plain(renderer.render_messages(session_messages(), 80, False))
        self.assertEqual(sum("Thinking..." in line for line in lines), 1)

    def test_shown_run_renders_the_thinking_text(self):
        renderer = TranscriptRenderer(load_theme("dark"))
        lines = plain(renderer.render_messages(session_messages(), 80, False))
        self.assertTrue(any("Let me list the directory." in line for line in lines))

    def test_text_after_thinking_still_renders(self):
        renderer = TranscriptRenderer(load_theme("dark"), show_thinking=False)
        messages = [AssistantMessage(
            content=[ThinkingContent(thinking="weighing the options"), TextContent(text="the answer")],
            stop_reason="stop")]
        lines = plain(renderer.render_messages(messages, 80, False))
        self.assertIn("Thinking...", lines[1])
        self.assertTrue(any("the answer" in line for line in lines))

    def test_shown_thinking_carries_the_thinking_style(self):
        # The shown text has to look like the hidden label: thinking colour, italic.
        theme = load_theme("dark")
        red, green, blue = theme.colors["thinkingText"]
        renderer = TranscriptRenderer(theme)
        lines = renderer.render_messages(session_messages(), 80, False)
        thinking = [line for line in lines if "Let me list the directory." in line][0]
        self.assertIn("\x1b[3m", thinking)
        self.assertIn(f"\x1b[38;2;{red};{green};{blue}m", thinking)
        label = TranscriptRenderer(theme, show_thinking=False).render_messages(session_messages(), 80, False)
        self.assertIn(f"\x1b[38;2;{red};{green};{blue}m", [line for line in label if "Thinking..." in line][0])

    def test_ordinary_assistant_text_is_left_unstyled(self):
        renderer = TranscriptRenderer(load_theme("dark"))
        lines = renderer.render_messages(
            [AssistantMessage(content=[TextContent(text="plain prose")], stop_reason="stop")], 80, False)
        prose = [line for line in lines if "plain prose" in line][0]
        self.assertNotIn("\x1b[3m", prose)
        self.assertNotIn("\x1b[38;2;", prose)


if __name__ == "__main__":
    unittest.main()