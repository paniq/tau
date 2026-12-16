"""Edit results echo the changed range back to the model.

The anchored diff used to live only in ``details`` (TUI-only), so a model that targeted the
wrong anchor got "Successfully replaced ..." with no way to see what it had done. These tests
pin the echo in the model-facing text: the removed and added rows, with the anchors the next
edit should use.
"""

import unittest

from .helpers import ExtensionTestCase


class EditEchoTest(ExtensionTestCase):
    def setUp(self):
        super().setUp()
        self.read = self.tool("read")["execute"]
        self.replace = self.tool("replace")["execute"]
        self.insert = self.tool("insert")["execute"]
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

    def echoed_rows(self, result):
        text = self.text_of(result)
        block = text.split("Diff (- removed, + added, space unchanged):")
        self.assertEqual(len(block), 2, f"no echoed diff in result text:\n{text}")
        rows = []
        for line in block[1].split("\n"):
            if line[:1] not in ("+", "-", " ") or line.strip(".") == "":
                continue
            rows.append((line[0], line[1:6], line[7:]))
        return rows
    def test_the_removed_and_added_rows_are_echoed(self):
        self.write_file("a.txt", "alpha\nbeta\ngamma\n")
        anchors = self.anchors()
        result = self.replace(
            "t1",
            {"path": "a.txt", "remove_from": anchors[1], "remove_to": anchors[1], "text": "BETA"},
            ctx=self.ctx(),
        )
        rows = self.echoed_rows(result)
        self.assertIn(("-", anchors[1], "beta"), rows)
        self.assertEqual(len(self.added(rows, "BETA")), 1)

    def test_the_echoed_plus_anchor_is_the_live_one(self):
        self.write_file("a.txt", "alpha\nbeta\ngamma\n")
        anchors = self.anchors()
        result = self.replace(
            "t1",
            {"path": "a.txt", "remove_from": anchors[1], "remove_to": anchors[1], "text": "BETA"},
            ctx=self.ctx(),
        )
        plus = self.added(self.echoed_rows(result), "BETA")[0]
        # The anchor the echo prints must be the anchor a follow-up edit resolves.
        after = self.anchors()
        self.assertIn(plus[1], after)
        self.text_of(
            self.replace(
                "t2",
                {"path": "a.txt", "remove_from": plus[1], "remove_to": plus[1], "text": "BETA2"},
                ctx=self.ctx(),
            )
        )
        self.assertEqual(self.read_file("a.txt"), "alpha\nBETA2\ngamma\n")

    def added(self, rows, content):
        return [row for row in rows if row[0] == "+" and row[2] == content]

    def test_insert_echoes_the_anchor_line_it_kept(self):
        self.write_file("a.txt", "one\ntwo\n")
        anchors = self.anchors()
        result = self.insert(
            "t1", {"path": "a.txt", "anchor": anchors[0], "text": "middle", "direction": "after"}, ctx=self.ctx()
        )
        rows = self.echoed_rows(result)
        self.assertIn((" ", anchors[0], "one"), rows)
        self.assertEqual(len(self.added(rows, "middle")), 1)

    def test_a_long_edit_is_clipped_with_a_marker(self):
        self.write_file("a.txt", "one\n" + "x\n" * 200)
        anchors = self.anchors()
        result = self.replace(
            "t1",
            {"path": "a.txt", "remove_from": anchors[0], "remove_to": anchors[0], "text": "y\n" * 120},
            ctx=self.ctx(),
        )
        text = self.text_of(result)
        self.assertIn("more diff line(s) not shown", text)
        echoed = text.split("space unchanged):", 1)[1]
        self.assertLess(len(echoed.encode("utf-8")), 12 * 1024)
        # The file itself is written in full.
        self.assertEqual(len(self.read_file("a.txt").split("\n")), 321)

    def test_undo_echoes_the_restored_lines(self):
        self.write_file("a.txt", "alpha\nbeta\n")
        anchors = self.anchors()
        self.replace(
            "t1",
            {"path": "a.txt", "remove_from": anchors[1], "remove_to": anchors[1], "text": "BETA"},
            ctx=self.ctx(),
        )
        result = self.undo("t2", {"path": "a.txt"}, ctx=self.ctx())
        rows = self.echoed_rows(result)
        self.assertEqual(len(self.added(rows, "beta")), 1)
        self.assertEqual(self.read_file("a.txt"), "alpha\nbeta\n")

    def test_a_batched_edit_echoes_its_diff(self):
        self.write_file("a.txt", "one\ntwo\n")
        anchors = self.anchors()
        message = {
            "role": "assistant",
            "content": [
                {"type": "toolCall", "id": "c1", "name": "replace",
                 "arguments": {"path": "a.txt", "remove_from": anchors[0], "remove_to": anchors[0], "text": "ONE"}},
                {"type": "toolCall", "id": "c2", "name": "replace",
                 "arguments": {"path": "a.txt", "remove_from": anchors[1], "remove_to": anchors[1], "text": "TWO"}},
            ],
        }
        self.batch.plan_assistant_message(message, self.cwd)
        self.replace("c1", message["content"][0]["arguments"], ctx=self.ctx())
        result = self.replace("c2", message["content"][1]["arguments"], ctx=self.ctx())
        text = self.text_of(result)
        self.assertIn("[batch 1: 2 edit(s) applied as one]", text)
        rows = self.echoed_rows(result)
        self.assertEqual(len(self.added(rows, "ONE")), 1)
        self.assertEqual(len(self.added(rows, "TWO")), 1)


if __name__ == "__main__":
    unittest.main()