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
        self.replace("c1", message["content"][0]["arguments"], ctx=self.ctx())
        self.replace("c2", message["content"][1]["arguments"], ctx=self.ctx())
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
    # -- several edits in one message ------------------------------------------

    def _run(self, calls):
        """Plan ``calls`` as one assistant message and execute them in order, as the loop does."""
        message = assistant_message([(cid, name, args) for cid, name, args in calls])
        self.batch.plan_assistant_message(message, self.cwd)
        out = []
        for cid, name, args in calls:
            try:
                out.append(self.text_of(self.tool(name)["execute"](cid, args, ctx=self.ctx())))
            except Exception as error:  # the agent loop turns a raise into an error result
                out.append(f"{type(error).__name__}: {error}")
        return out

    def test_five_edits_compose_in_document_order(self):
        self.write_file("a.txt", "\n".join(f"line {i:02d}" for i in range(20)) + "\n")
        anchors = self.anchors()
        self._run([
            ("c1", "replace", {"path": "a.txt", "remove_from": anchors[1], "remove_to": anchors[1], "text": "A\nA2\nA3"}),
            ("c2", "replace", {"path": "a.txt", "remove_from": anchors[5], "remove_to": anchors[6], "text": "B"}),
            ("c3", "replace", {"path": "a.txt", "remove_from": anchors[12], "remove_to": anchors[12], "text": ""}),
            ("c4", "replace", {"path": "a.txt", "remove_from": anchors[15], "remove_to": anchors[15], "text": "D\nD2"}),
            ("c5", "replace", {"path": "a.txt", "remove_from": anchors[18], "remove_to": anchors[18], "text": "E"}),
        ])
        expected = []
        for index in range(20):
            if index == 1:
                expected += ["A", "A2", "A3"]
            elif index == 5:
                expected += ["B"]
            elif index in (6, 12):
                continue
            elif index == 15:
                expected += ["D", "D2"]
            elif index == 18:
                expected += ["E"]
            else:
                expected.append(f"line {index:02d}")
        self.assertEqual(self.read_file("a.txt"), "\n".join(expected) + "\n")

    def test_adjacent_members_do_not_collide(self):
        self.write_file("a.txt", "\n".join(f"line {i}" for i in range(10)) + "\n")
        anchors = self.anchors()
        self._run([
            ("c1", "replace", {"path": "a.txt", "remove_from": anchors[4], "remove_to": anchors[4], "text": "X"}),
            ("c2", "replace", {"path": "a.txt", "remove_from": anchors[5], "remove_to": anchors[5], "text": "Y"}),
            ("c3", "replace", {"path": "a.txt", "remove_from": anchors[6], "remove_to": anchors[6], "text": "Z"}),
        ])
        self.assertEqual(self.read_file("a.txt").split("\n")[4:7], ["X", "Y", "Z"])

    def test_an_insert_mixes_with_replaces(self):
        self.write_file("a.txt", "\n".join(f"line {i}" for i in range(12)) + "\n")
        anchors = self.anchors()
        self._run([
            ("c1", "replace", {"path": "a.txt", "remove_from": anchors[3], "remove_to": anchors[3], "text": "R3"}),
            ("c2", "insert", {"path": "a.txt", "anchor": anchors[7], "text": "INS", "direction": "after"}),
            ("c3", "replace", {"path": "a.txt", "remove_from": anchors[9], "remove_to": anchors[9], "text": "R9"}),
        ])
        got = self.read_file("a.txt").split("\n")
        self.assertEqual(got[3], "R3")
        self.assertEqual(got[8], "INS")
        self.assertEqual(got[10], "R9")

    def test_replace_match_is_a_batch_member(self):
        self.write_file("a.txt", "value = 2 * 2\nother\nthird\n")
        anchors = self.anchors()
        out = self._run([
            ("c1", "replace_match", {"path": "a.txt", "replace_from": anchors[0], "replace_to": anchors[0],
                                     "match": "2 * 2", "replacement": "x"}),
            ("c2", "replace", {"path": "a.txt", "remove_from": anchors[2], "remove_to": anchors[2], "text": "THIRD"}),
        ])
        self.assertEqual(self.read_file("a.txt"), "value = x\nother\nTHIRD\n")
        self.assertIn("[batch 1: 2 edit(s) applied as one]", out[-1])

    def test_overlapping_members_abort_the_whole_batch(self):
        self.write_file("a.txt", "\n".join(f"line {i}" for i in range(12)) + "\n")
        before = self.read_file("a.txt")
        anchors = self.anchors()
        out = self._run([
            ("c1", "replace", {"path": "a.txt", "remove_from": anchors[4], "remove_to": anchors[7], "text": "X"}),
            ("c2", "replace", {"path": "a.txt", "remove_from": anchors[6], "remove_to": anchors[9], "text": "Y"}),
        ])
        self.assertTrue(any("E_BATCH_OVERLAP" in text for text in out), out)
        self.assertEqual(self.read_file("a.txt"), before)

    def test_a_member_whose_anchor_names_no_file_does_not_break_planning(self):
        """Anchors that resolve to no file leave the call to report its own error."""
        self.write_file("a.txt", "one\ntwo\n")
        anchors = self.anchors()
        out = self._run([
            ("c1", "replace", {"path": "a.txt", "remove_from": anchors[0], "remove_to": anchors[0], "text": "ONE"}),
            ("c2", "replace", {"remove_from": "zzzzz", "remove_to": "zzzzz", "text": "GUESS"}),
        ])
        self.assertEqual(self.read_file("a.txt"), "ONE\ntwo\n")
        self.assertTrue(any("zzzzz" in text for text in out), out)

    def test_one_undo_reverts_a_five_edit_batch(self):
        self.write_file("a.txt", "\n".join(f"line {i:02d}" for i in range(20)) + "\n")
        before = self.read_file("a.txt")
        anchors = self.anchors()
        self._run([
            ("c1", "replace", {"path": "a.txt", "remove_from": anchors[1], "remove_to": anchors[3], "text": "X\nY"}),
            ("c2", "replace", {"path": "a.txt", "remove_from": anchors[8], "remove_to": anchors[8], "text": ""}),
            ("c3", "replace", {"path": "a.txt", "remove_from": anchors[15], "remove_to": anchors[15], "text": "Z"}),
        ])
        self.text_of(self.undo("t9", {"path": "a.txt"}, ctx=self.ctx()))
        self.assertEqual(self.read_file("a.txt"), before)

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