"""Batch commits: several same-file edits in one assistant message apply as one change."""

import unittest

from tau.tui.theme import load_theme

from .helpers import ExtensionTestCase


def assistant_message(calls):
    return {
        "role": "assistant",
        "content": [
            {"type": "toolCall", "id": call_id, "name": name, "arguments": arguments}
            for call_id, name, arguments in calls
        ],
    }


class BatchTest(ExtensionTestCase):
    def setUp(self):
        super().setUp()
        self.read = self.tool("read")["execute"]
        self.replace = self.tool("replace")["execute"]
        self.undo = self.tool("undo_last_change")["execute"]
        self.batch = self._module("batch")

    def _module(self, name):
        import importlib

        return importlib.import_module(f"hashline_under_test.{name}")

    def tearDown(self):
        self.batch.reset_batch_state_for_tests()
        super().tearDown()

    def anchors(self, name="a.txt"):
        text = self.text_of(self.read("t0", {"path": name}, ctx=self.ctx()))
        return [line.split("│", 1)[0] for line in text.split("\n") if "│" in line]

    def test_two_edits_in_one_message_commit_together(self):
        self.write_file("a.txt", "one\ntwo\nthree\n")
        anchors = self.anchors()
        message = assistant_message(
            [
                ("c1", "replace", {"path": "a.txt", "remove_from": anchors[0], "remove_to": anchors[0], "text": "ONE"}),
                ("c2", "replace", {"path": "a.txt", "remove_from": anchors[2], "remove_to": anchors[2], "text": "THREE"}),
            ]
        )
        self.batch.plan_assistant_message(message, self.cwd)
        first = self.replace("c1", message["content"][0]["arguments"], ctx=self.ctx())
        second = self.replace("c2", message["content"][1]["arguments"], ctx=self.ctx())
        self.assertEqual(self.read_file("a.txt"), "ONE\ntwo\nTHREE\n")
        # One undo reverts the whole batch.
        self.text_of(self.undo("t3", {"path": "a.txt"}, ctx=self.ctx()))
        self.assertEqual(self.read_file("a.txt"), "one\ntwo\nthree\n")

    def test_the_final_member_carries_a_batch_diff_header(self):
        self.write_file("a.txt", "one\ntwo\n")
        anchors = self.anchors()
        message = assistant_message(
            [
                ("c1", "replace", {"path": "a.txt", "remove_from": anchors[0], "remove_to": anchors[0], "text": "ONE"}),
                ("c2", "replace", {"path": "a.txt", "remove_from": anchors[1], "remove_to": anchors[1], "text": "TWO"}),
            ]
        )
        self.batch.plan_assistant_message(message, self.cwd)
        self.replace("c1", message["content"][0]["arguments"], ctx=self.ctx())
        last = self.replace("c2", message["content"][1]["arguments"], ctx=self.ctx())
        details = last.details
        self.assertTrue(details["batch"]["last"])
        self.assertTrue(details["diff"].startswith("batch "), details["diff"])
        # The header line has no line number of its own.
        self.assertIsNone(details["diffLineNumbers"][0])
        self.assertEqual(len(details["diffLineNumbers"]), len(details["diff"].split("\n")))

    def test_a_single_edit_is_not_batched(self):
        self.write_file("a.txt", "one\n")
        anchors = self.anchors()
        message = assistant_message(
            [("c1", "replace", {"path": "a.txt", "remove_from": anchors[0], "remove_to": anchors[0], "text": "ONE"})]
        )
        self.batch.plan_assistant_message(message, self.cwd)
        result = self.replace("c1", message["content"][0]["arguments"], ctx=self.ctx())
        self.assertNotIn("batch", result.details)

    def test_batched_diff_renders_with_its_header(self):
        theme = load_theme("dark")
        result = _FakeResult(
            "[batch 1: 2 edit(s) applied as one]\nbatch 1:\n  abcde│one\n-fffff│two\n+ggggg│TWO",
            {
                "diff": "batch 1:\n  abcde│one\n-fffff│two\n+ggggg│TWO",
                "diffLineNumbers": [None, 1, 2, 2],
                "batch": {"size": 2, "last": True},
            },
        )
        lines = self.ext.renderers.render_edit_result(result, theme, {})
        plain = [strip(line) for line in lines]
        self.assertEqual(plain[0], "batch 1:")
        self.assertEqual(plain[1], "1 │   abcde│one")
        self.assertEqual(plain[2], "2 │ -fffff│two")
        self.assertEqual(plain[3], "2 │ +ggggg│TWO")

    def test_queued_member_renders_the_queue_line(self):
        theme = load_theme("dark")
        result = _FakeResult("queued", {"batch": {"id": 2, "size": 3, "last": False}})
        lines = self.ext.renderers.render_edit_result(result, theme, {})
        self.assertEqual([strip(line) for line in lines], ["In batch 2 (queued)"])


class _FakeResult:
    def __init__(self, text, details):
        self.content = [type("Block", (), {"type": "text", "text": text})()]
        self.details = details
        self.is_error = False


def strip(line):
    from tau.tui.tree import _ESCAPE_RE

    return _ESCAPE_RE.sub("", line)


if __name__ == "__main__":
    unittest.main()