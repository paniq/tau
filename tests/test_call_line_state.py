"""Argument placeholders on tool call lines.

A tool call's arguments arrive as one JSON string, so while they stream the parsed
arguments are only a prefix of what is coming: an absent key has not been sent yet,
it is not missing.
"""

import os
import tempfile
import unittest
from types import SimpleNamespace

from tau.tui.app import Editor, InteractiveApp, TranscriptRenderer, _ESCAPE_RE
from tau.tui.theme import load_theme


def plain(text):
    return _ESCAPE_RE.sub("", text)


class CallLinePlaceholderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.renderer = TranscriptRenderer(load_theme("dark"))
        self.renderer.cwd = self.tmp.name

    def line(self, name, args, final):
        context = {"cwd": self.tmp.name, "arguments_final": final}
        return plain(self.renderer._format_tool_call_line(name, args, context))

    def test_write_without_a_path_shows_a_placeholder_while_streaming(self):
        self.assertEqual(self.line("write", {}, final=False), "write ...")

    def test_write_without_a_path_is_invalid_once_the_call_is_final(self):
        self.assertEqual(self.line("write", {}, final=True), "write [invalid arg]")

    def test_a_path_arriving_late_replaces_the_placeholder(self):
        line = self.line("write", {"file_path": "a.txt"}, final=False)
        self.assertEqual(line, "write a.txt")

    def test_bash_command_follows_the_same_rule(self):
        self.assertEqual(self.line("bash", {}, final=False), "$ ...")
        self.assertEqual(self.line("bash", {}, final=True), "$ [invalid arg]")

    def test_grep_and_find_patterns_follow_the_same_rule(self):
        self.assertEqual(self.line("grep", {}, final=False), "grep ... in .")
        self.assertEqual(self.line("grep", {}, final=True), "grep [invalid arg] in .")
        self.assertEqual(self.line("find", {}, final=False), "find ... in .")
        self.assertEqual(self.line("find", {}, final=True), "find [invalid arg] in .")


class ArgumentsFinalFlagTest(unittest.TestCase):
    """`arguments_final` is derived from the block's state, not from the arguments."""

    def setUp(self):
        self.renderer = TranscriptRenderer(load_theme("dark"))
        self.renderer._results_by_id = {}
        self.renderer.running_calls = set()
        self.seen = []
        original = self.renderer._format_tool_call_line
        self.renderer._format_tool_call_line = lambda name, args, context=None: (
            self.seen.append(context) or original(name, args, context)
        )

    def flag_for(self, block):
        self.renderer._render_tool_block(block, 60)
        return self.seen[-1]["arguments_final"]

    def test_a_call_still_streaming_is_drafting(self):
        block = {"id": "c1", "name": "bash", "arguments": {}}
        self.assertFalse(self.flag_for(block))

    def test_a_call_with_a_result_is_final(self):
        self.renderer._results_by_id["c2"] = SimpleNamespace(isError=False, content=[])
        self.assertTrue(self.flag_for({"id": "c2", "name": "bash", "arguments": {}}))

    def test_a_running_call_is_final(self):
        self.renderer.running_calls.add("c3")
        self.assertTrue(self.flag_for({"id": "c3", "name": "bash", "arguments": {}}))


if __name__ == "__main__":
    unittest.main()
