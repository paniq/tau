"""End-to-end tests for the hashline-edit-pro tools.

Each test drives a tool the way the agent loop does: a params dict in, an
``AgentToolResult`` out, with real files under a temporary working directory and a
temporary extension state directory.
"""

import os
import unittest

from .helpers import ExtensionTestCase


class ReadToolTest(ExtensionTestCase):
    def setUp(self):
        super().setUp()
        self.read = self.tool("read")["execute"]

    def test_rows_carry_an_anchor_and_the_separator(self):
        self.write_file("a.txt", "alpha\nbeta\ngamma\n")
        text = self.text_of(self.read("t1", {"path": "a.txt"}, ctx=self.ctx()))
        lines = text.split("\n")
        self.assertEqual(len(lines), 3)
        for line in lines:
            anchor, _, content = line.partition("│")
            self.assertRegex(anchor, r"^[a-z]{5}$")
        self.assertEqual([line.split("│", 1)[1] for line in lines], ["alpha", "beta", "gamma"])

    def test_offset_and_limit_page_through_the_file(self):
        self.write_file("a.txt", "\n".join(f"line {i}" for i in range(1, 11)) + "\n")
        text = self.text_of(self.read("t1", {"path": "a.txt", "offset": 3, "limit": 2}, ctx=self.ctx()))
        self.assertIn("line 3", text)
        self.assertIn("line 4", text)
        self.assertNotIn("line 5", text)
        self.assertIn("Use offset=", text)

    def test_offset_beyond_the_end_is_reported(self):
        self.write_file("a.txt", "one\ntwo\n")
        text = self.text_of(self.read("t1", {"path": "a.txt", "offset": 9}, ctx=self.ctx()))
        self.assertIn("beyond end of file", text)

    def test_empty_file_suggests_insert(self):
        self.write_file("empty.txt", "")
        text = self.text_of(self.read("t1", {"path": "empty.txt"}, ctx=self.ctx()))
        self.assertIn("File is empty", text)

    def test_missing_file_raises(self):
        with self.assertRaises(Exception):
            self.read("t1", {"path": "nope.txt"}, ctx=self.ctx())

    def test_served_anchor_works_as_an_offset(self):
        self.write_file("a.txt", "\n".join(f"line {i}" for i in range(1, 21)) + "\n")
        first = self.text_of(self.read("t1", {"path": "a.txt", "limit": 5}, ctx=self.ctx()))
        anchor = first.split("\n")[4].split("│", 1)[0]
        second = self.text_of(self.read("t2", {"path": "a.txt", "offset": anchor}, ctx=self.ctx()))
        self.assertIn("line 5", second.split("\n")[0])

    def test_stale_anchor_offset_is_rejected(self):
        self.write_file("a.txt", "one\ntwo\n")
        with self.assertRaises(Exception) as caught:
            self.read("t1", {"path": "a.txt", "offset": "zzzzz"}, ctx=self.ctx())
        self.assertIn("zzzzz", str(caught.exception))


class ReplaceToolTest(ExtensionTestCase):
    def setUp(self):
        super().setUp()
        self.read = self.tool("read")["execute"]
        self.replace = self.tool("replace")["execute"]

    def anchors(self, name="a.txt", **params):
        text = self.text_of(self.read("t1", dict({"path": name}, **params), ctx=self.ctx()))
        return [line.split("│", 1)[0] for line in text.split("\n") if "│" in line]

    def test_replaces_one_line_and_rewrites_the_file(self):
        self.write_file("a.txt", "alpha\nbeta\ngamma\n")
        anchors = self.anchors()
        result = self.replace(
            "t2",
            {"path": "a.txt", "remove_from": anchors[1], "remove_to": anchors[1], "text": "BETA"},
            ctx=self.ctx(),
        )
        self.assertEqual(self.read_file("a.txt"), "alpha\nBETA\ngamma\n")
        self.assertTrue(self.text_of(result).startswith("Successfully replaced in "))
        details = getattr(result, "details", None) or {}
        self.assertIn("BETA", details["diff"])
        self.assertTrue(details["patch"])
        self.assertEqual(details["metrics"]["classification"], "applied")
        self.assertEqual(details["metrics"]["removed_lines"], 1)
        self.assertEqual(details["metrics"]["added_lines"], 1)

    def test_noop_edit_reports_classification(self):
        self.write_file("a.txt", "alpha\nbeta\n")
        anchors = self.anchors()
        result = self.replace(
            "t2",
            {"path": "a.txt", "remove_from": anchors[0], "remove_to": anchors[0], "text": "alpha"},
            ctx=self.ctx(),
        )
        text = self.text_of(result)
        self.assertTrue(text.startswith("No changes made to "))
        self.assertIn("Classification: noop", text)
        details = getattr(result, "details", None) or {}
        self.assertEqual(details["metrics"]["classification"], "noop")
        self.assertEqual(details["classification"], "noop")

    def test_replaces_a_range(self):
        self.write_file("a.txt", "one\ntwo\nthree\n")
        anchors = self.anchors()
        self.replace(
            "t2",
            {
                "path": "a.txt",
                "remove_from": anchors[0],
                "remove_to": anchors[1],
                "text": "merged",
            },
            ctx=self.ctx(),
        )
        self.assertEqual(self.read_file("a.txt"), "merged\nthree\n")

    def test_a_rejected_edit_keeps_its_anchor(self):
        """Strict input rejects the call after the pipeline ran; the target anchor must survive."""
        self.write_file("a.txt", "one\ntwo\nthree\n")
        anchors = self.anchors()
        config = self.ext.config.config_path()
        with open(config, "w", encoding="utf-8") as handle:
            handle.write('{"strictInput": true}')
        with self.assertRaises(Exception) as caught:
            self.replace(
                "t2",
                {"path": "a.txt", "remove_from": anchors[1].upper(), "remove_to": anchors[1], "text": ""},
                ctx=self.ctx(),
            )
        self.assertIn("Strict-input mode", str(caught.exception))
        self.assertEqual(self.read_file("a.txt"), "one\ntwo\nthree\n")
        # The same deletion, spelled correctly, works: nothing was freed by the rejection.
        self.text_of(
            self.replace("t3", {"path": "a.txt", "remove_from": anchors[1], "remove_to": anchors[1], "text": ""}, ctx=self.ctx())
        )
        self.assertEqual(self.read_file("a.txt"), "one\nthree\n")

    def test_empty_text_deletes_the_range(self):
        self.write_file("a.txt", "one\ntwo\nthree\n")
        anchors = self.anchors()
        self.replace(
            "t2",
            {"path": "a.txt", "remove_from": anchors[1], "remove_to": anchors[1], "text": ""},
            ctx=self.ctx(),
        )
        self.assertEqual(self.read_file("a.txt"), "one\nthree\n")

    def test_preserves_crlf_endings(self):
        self.write_file("a.txt", "one\r\ntwo\r\nthree\r\n")
        anchors = self.anchors()
        self.replace(
            "t2",
            {"path": "a.txt", "remove_from": anchors[1], "remove_to": anchors[1], "text": "TWO"},
            ctx=self.ctx(),
        )
        self.assertEqual(self.read_file("a.txt"), "one\r\nTWO\r\nthree\r\n")

    def test_stale_anchor_is_rejected_and_the_file_is_untouched(self):
        self.write_file("a.txt", "alpha\nbeta\n")
        anchors = self.anchors()
        self.write_file("a.txt", "alpha\nBETA CHANGED\n")
        with self.assertRaises(Exception):
            self.replace(
                "t2",
                {"path": "a.txt", "remove_from": anchors[1], "remove_to": anchors[1], "text": "x"},
                ctx=self.ctx(),
            )
        self.assertEqual(self.read_file("a.txt"), "alpha\nBETA CHANGED\n")
    def test_reversed_range_is_swapped(self):
        self.write_file("a.txt", "one\ntwo\nthree\n")
        anchors = self.anchors()
        self.replace(
            "t2",
            {
                "path": "a.txt",
                "remove_from": anchors[2],
                "remove_to": anchors[0],
                "text": "swapped",
            },
            ctx=self.ctx(),
        )
        self.assertEqual(self.read_file("a.txt"), "swapped\n")

    def test_result_carries_a_diff(self):
        self.write_file("a.txt", "alpha\nbeta\n")
        anchors = self.anchors()
        result = self.replace(
            "t2",
            {"path": "a.txt", "remove_from": anchors[0], "remove_to": anchors[0], "text": "ALPHA"},
            ctx=self.ctx(),
        )
        details = getattr(result, "details", None) or {}
        self.assertIn("diff", details)
        self.assertIn("ALPHA", details["diff"])


class ReplaceMatchToolTest(ExtensionTestCase):
    def setUp(self):
        super().setUp()
        self.read = self.tool("read")["execute"]
        self.replace_match = self.tool("replace_match")["execute"]

    def anchors(self, name="a.txt"):
        text = self.text_of(self.read("t1", {"path": name}, ctx=self.ctx()))
        return [line.split("│", 1)[0] for line in text.split("\n") if "│" in line]

    def test_replaces_the_first_occurrence_in_a_range(self):
        self.write_file("a.txt", "let x = 1\nlet x = 2\n")
        anchors = self.anchors()
        self.replace_match(
            "t2",
            {
                "path": "a.txt",
                "replace_from": anchors[0],
                "replace_to": anchors[0],
                "match": "x",
                "replacement": "y",
            },
            ctx=self.ctx(),
        )
        self.assertEqual(self.read_file("a.txt"), "let y = 1\nlet x = 2\n")

    def test_replaces_every_occurrence_in_the_range(self):
        self.write_file("a.txt", "foo foo\n")
        anchors = self.anchors()
        self.replace_match(
            "t2",
            {
                "path": "a.txt",
                "replace_from": anchors[0],
                "replace_to": anchors[0],
                "match": "foo",
                "replacement": "bar",
            },
            ctx=self.ctx(),
        )
        self.assertEqual(self.read_file("a.txt"), "bar bar\n")
    def test_missing_match_text_is_refused(self):
        self.write_file("a.txt", "hello world\n")
        anchors = self.anchors()
        with self.assertRaises(Exception):
            self.replace_match(
                "t2",
                {
                    "path": "a.txt",
                    "replace_from": anchors[0],
                    "replace_to": anchors[0],
                    "match": "nope",
                    "replacement": "x",
                },
                ctx=self.ctx(),
            )

    def test_embedded_match_is_refused_without_allow_embedded(self):
        self.write_file("a.txt", "prefix_foo suffix\n")
        anchors = self.anchors()
        with self.assertRaises(Exception) as caught:
            self.replace_match(
                "t2",
                {
                    "path": "a.txt",
                    "replace_from": anchors[0],
                    "replace_to": anchors[0],
                    "match": "foo",
                    "replacement": "bar",
                },
                ctx=self.ctx(),
            )
        message = str(caught.exception)
        self.assertIn("prefix_foo", message)
        self.assertEqual(self.read_file("a.txt"), "prefix_foo suffix\n")


class InsertToolTest(ExtensionTestCase):
    def setUp(self):
        super().setUp()
        self.read = self.tool("read")["execute"]
        self.insert = self.tool("insert")["execute"]

    def anchors(self, name="a.txt"):
        text = self.text_of(self.read("t1", {"path": name}, ctx=self.ctx()))
        return [line.split("│", 1)[0] for line in text.split("\n") if "│" in line]

    def test_inserts_after_and_before(self):
        self.write_file("a.txt", "one\nthree\n")
        anchors = self.anchors()
        self.insert("t2", {"path": "a.txt", "anchor": anchors[0], "direction": "after", "text": "two"}, ctx=self.ctx())
        self.assertEqual(self.read_file("a.txt"), "one\ntwo\nthree\n")
        anchors = self.anchors()
        self.insert(
            "t3",
            {"path": "a.txt", "anchor": anchors[0], "direction": "before", "text": "zero"},
            ctx=self.ctx(),
        )
        self.assertEqual(self.read_file("a.txt"), "zero\none\ntwo\nthree\n")

    def test_empty_text_inserts_a_blank_line(self):
        self.write_file("a.txt", "one\n")
        anchors = self.anchors()
        self.insert("t2", {"path": "a.txt", "anchor": anchors[0], "direction": "after", "text": ""}, ctx=self.ctx())
        self.assertEqual(self.read_file("a.txt"), "one\n\n")


class CopyMoveToolTest(ExtensionTestCase):
    def setUp(self):
        super().setUp()
        self.read = self.tool("read")["execute"]
        self.copy = self.tool("copy")["execute"]
        self.move = self.tool("move")["execute"]

    def anchors(self, name="a.txt"):
        text = self.text_of(self.read("t1", {"path": name}, ctx=self.ctx()))
        return [line.split("│", 1)[0] for line in text.split("\n") if "│" in line]

    def test_copy_duplicates_a_block(self):
        self.write_file("a.txt", "one\ntwo\nthree\n")
        anchors = self.anchors()
        self.copy(
            "t2",
            {
                "path": "a.txt",
                "source_from": anchors[0],
                "source_to": anchors[1],
                "anchor": anchors[2],
                "direction": "after",
            },
            ctx=self.ctx(),
        )
        self.assertEqual(self.read_file("a.txt"), "one\ntwo\nthree\none\ntwo\n")

    def test_move_relocates_a_block(self):
        self.write_file("a.txt", "one\ntwo\nthree\n")
        anchors = self.anchors()
        self.move(
            "t2",
            {
                "path": "a.txt",
                "source_from": anchors[0],
                "source_to": anchors[0],
                "anchor": anchors[2],
                "direction": "after",
            },
            ctx=self.ctx(),
        )
        self.assertEqual(self.read_file("a.txt"), "two\nthree\none\n")

    def test_copy_refuses_an_overlapping_destination(self):
        self.write_file("a.txt", "one\ntwo\n")
        anchors = self.anchors()
        with self.assertRaises(Exception):
            self.copy(
                "t2",
                {
                    "path": "a.txt",
                    "source_from": anchors[0],
                    "source_to": anchors[1],
                    "anchor": anchors[0],
                    "direction": "after",
                },
                ctx=self.ctx(),
            )


class GrepToolTest(ExtensionTestCase):
    def setUp(self):
        super().setUp()
        self.grep = self.tool("grep")["execute"]

    def test_finds_matching_lines_with_anchors(self):
        self.write_file("a.txt", "alpha\nbeta target\ngamma\n")
        text = self.text_of(self.grep("t1", {"pattern": "target", "path": "."}, ctx=self.ctx()))
        self.assertIn("=== a.txt ===", text)
        row = [line for line in text.split("\n") if "beta target" in line][0]
        # Rows look like "2:│anchor│content".
        line_number, _, rest = row.partition(":│")
        anchor, _, content = rest.partition("│")
        self.assertEqual(line_number, "2")
        self.assertRegex(anchor, r"^[a-z]{5}$")
        self.assertEqual(content, "beta target")
    def test_respects_the_glob_filter(self):
        self.write_file("keep.txt", "needle here\n")
        self.write_file("skip.md", "needle there\n")
        text = self.text_of(self.grep("t1", {"pattern": "needle", "path": ".", "glob": "*.txt"}, ctx=self.ctx()))
        self.assertIn("keep.txt", text)
        self.assertNotIn("skip.md", text)

    def test_no_match_reports_nothing(self):
        self.write_file("a.txt", "alpha\n")
        text = self.text_of(self.grep("t1", {"pattern": "zzz", "path": "."}, ctx=self.ctx()))
        self.assertNotIn("alpha", text)

    def test_context_rows_are_served_for_editing(self):
        self.write_file("a.txt", "alpha\nbeta target\ngamma\n")
        text = self.text_of(self.grep("t1", {"pattern": "target", "path": ".", "context": 1}, ctx=self.ctx()))
        # The context row for line 1 prints its anchor; it must be editable, not just shown.
        ctx_row = [line for line in text.split("\n") if line.startswith("1-│")][0]
        anchor = ctx_row.split("│")[1]
        replace = self.tool("replace")["execute"]
        result = self.text_of(
            replace(
                "t2",
                {"path": "a.txt", "remove_from": anchor, "remove_to": anchor, "text": "ALPHA"},
                ctx=self.ctx(),
            )
        )
        self.assertTrue(result.startswith("Successfully replaced in "))
        self.assertEqual(self.read_file("a.txt"), "ALPHA\nbeta target\ngamma\n")

class RangeStaleRecoveryTest(ExtensionTestCase):
    """An E_RANGE_STALE error prints the range with fresh anchors and says to retry with them."""

    def setUp(self):
        super().setUp()
        self.read = self.tool("read")["execute"]
        self.replace = self.tool("replace")["execute"]
        self.insert = self.tool("insert")["execute"]
        self.registry = self.ext.anchor_registry
        self.write_file(
            "a.txt", "\n".join(f"  import {{ A{i} }} from './m{i}.js';" for i in range(20)) + "\n"
        )

    def anchor_for(self, text, offset, limit):
        served = self.text_of(self.read("t", {"path": "a.txt", "offset": offset, "limit": limit}, ctx=self.ctx()))
        for line in served.split("\n"):
            if "│" in line and line.split("│", 1)[1] == text:
                return line.split("│", 1)[0]
        self.fail(f"line {text!r} was not served")

    def forget_this_session(self):
        """Drop the live registry the way /clear-anchors (or a reload) does; the file is untouched."""
        self.registry.clear_registry()

    def test_the_printed_fresh_anchor_is_live_for_the_retry(self):
        anchor = self.anchor_for("  import { A15 } from './m15.js';", 14, 6)
        self.forget_this_session()
        # A read of another region re-claims the file's anchors but serves only that region.
        self.text_of(self.read("t", {"path": "a.txt", "offset": 1, "limit": 4}, ctx=self.ctx()))

        with self.assertRaises(Exception) as caught:
            self.replace("t", {"path": "a.txt", "remove_from": anchor, "remove_to": anchor, "text": "X"}, ctx=self.ctx())
        message = str(caught.exception)
        self.assertIn("E_RANGE_STALE", message)
        self.assertIn(f"{anchor}│  import {{ A15 }}", message)
        self.assertEqual(self.read_file("a.txt").split("\n")[15], "  import { A15 } from './m15.js';")

        # The hint says retry without a read; the anchor it printed must accept that.
        result = self.text_of(
            self.replace("t", {"path": "a.txt", "remove_from": anchor, "remove_to": anchor, "text": "X"}, ctx=self.ctx())
        )
        self.assertTrue(result.startswith("Successfully replaced in "), result)
        self.assertEqual(self.read_file("a.txt").split("\n")[15], "X")

    def test_insert_can_retry_with_a_printed_anchor_too(self):
        anchor = self.anchor_for("  import { A3 } from './m3.js';", 1, 6)
        self.forget_this_session()
        self.text_of(self.read("t", {"path": "a.txt", "offset": 14, "limit": 4}, ctx=self.ctx()))
        with self.assertRaises(Exception) as caught:
            self.insert("t", {"path": "a.txt", "anchor": anchor, "text": "NEW", "direction": "after"}, ctx=self.ctx())
        self.assertIn("E_RANGE_STALE", str(caught.exception))
        self.text_of(
            self.insert("t", {"path": "a.txt", "anchor": anchor, "text": "NEW", "direction": "after"}, ctx=self.ctx())
        )
        got = self.read_file("a.txt").split("\n")
        got = self.read_file("a.txt").split("\n")
        self.assertEqual(got[3], "  import { A3 } from './m3.js';")
        self.assertEqual(got[4], "NEW")
        self.assertEqual(got[5], "  import { A4 } from './m4.js';")
class UndoToolTest(ExtensionTestCase):
    def setUp(self):
        super().setUp()
        self.read = self.tool("read")["execute"]
        self.replace = self.tool("replace")["execute"]
        self.undo = self.tool("undo_last_change")["execute"]

    def anchors(self, name="a.txt"):
        text = self.text_of(self.read("t1", {"path": name}, ctx=self.ctx()))
        return [line.split("│", 1)[0] for line in text.split("\n") if "│" in line]

    def test_undo_restores_the_previous_content(self):
        self.write_file("a.txt", "alpha\nbeta\n")
        anchors = self.anchors()
        self.replace(
            "t2",
            {"path": "a.txt", "remove_from": anchors[0], "remove_to": anchors[0], "text": "ALPHA"},
            ctx=self.ctx(),
        )
        self.assertEqual(self.read_file("a.txt"), "ALPHA\nbeta\n")
        self.text_of(self.undo("t3", {"path": "a.txt"}, ctx=self.ctx()))
        self.assertEqual(self.read_file("a.txt"), "alpha\nbeta\n")

    def test_undo_without_history_is_an_error(self):
        self.write_file("a.txt", "alpha\n")
        with self.assertRaises(Exception) as caught:
            self.undo("t2", {"path": "a.txt"}, ctx=self.ctx())
        self.assertIn("E_UNDO_NONE", str(caught.exception))
        self.assertEqual(self.read_file("a.txt"), "alpha\n")

    def test_undo_reports_a_minimal_diff(self):
        self.write_file("a.txt", "alpha\nbeta\ngamma\n")
        anchors = self.anchors()
        self.replace(
            "t2",
            {"path": "a.txt", "remove_from": anchors[1], "remove_to": anchors[1], "text": "BETA"},
            ctx=self.ctx(),
        )
        result = self.undo("t3", {"path": "a.txt"}, ctx=self.ctx())
        text = self.text_of(result)
        self.assertIn("Removed 1 line(s), restored 1 line(s).", text)
        diff = result.details["diff"]
        # Only the changed line appears, as a removal of the edit and a restoration.
        self.assertNotIn("alpha", diff.split("\n")[0] if diff.startswith("alpha") else "")
        changed = [line for line in diff.split("\n") if line.startswith(("+", "-"))]
        self.assertEqual(len(changed), 2)
        self.assertTrue(any("BETA" in line for line in changed))
        self.assertTrue(any("beta" in line for line in changed))

    def test_undo_restores_the_anchor_snapshot(self):
        self.write_file("a.txt", "alpha\nbeta\n")
        before = self.anchors()
        self.replace(
            "t2",
            {"path": "a.txt", "remove_from": before[1], "remove_to": before[1], "text": "BETA"},
            ctx=self.ctx(),
        )
        self.undo("t3", {"path": "a.txt"}, ctx=self.ctx())
        self.assertEqual(self.anchors(), before)


class HashStoreTest(ExtensionTestCase):
    """The snapshot store is what makes anchors survive across processes."""

    def snapshot(self):
        store = self.ext.hash_store.load_hash_store()
        return self.ext.hash_store.get_allocated_state(store, os.path.join(self.cwd, "a.txt"))

    def test_read_persists_the_allocation(self):
        self.write_file("a.txt", "alpha\nbeta\n")
        self.tool("read")["execute"]("t1", {"path": "a.txt"}, ctx=self.ctx())
        state = self.snapshot()
        self.assertIsNotNone(state)
        self.assertEqual(len(state["anchors"]), 2)

    def test_edit_persists_the_result_allocation(self):
        self.write_file("a.txt", "alpha\nbeta\n")
        read = self.tool("read")["execute"]
        before = self.text_of(read("t1", {"path": "a.txt"}, ctx=self.ctx()))
        first, second = [line.split("│", 1)[0] for line in before.split("\n")]
        self.tool("replace")["execute"](
            "t2",
            {"path": "a.txt", "remove_from": second, "remove_to": second, "text": "BETA"},
            ctx=self.ctx(),
        )
        state = self.snapshot()
        # Unchanged lines keep their anchor; the changed line gets a new one.
        self.assertEqual(state["anchors"][0], first)
        self.assertNotEqual(state["anchors"][1], second)

    def test_anchors_are_stable_for_unchanged_lines_after_an_edit(self):
        self.write_file("a.txt", "one\ntwo\nthree\n")
        read = self.tool("read")["execute"]
        before = [line.split("│", 1)[0] for line in self.text_of(read("t1", {"path": "a.txt"}, ctx=self.ctx())).split("\n")]
        self.tool("replace")["execute"](
            "t2",
            {"path": "a.txt", "remove_from": before[1], "remove_to": before[1], "text": "TWO CHANGED"},
            ctx=self.ctx(),
        )
        after = [line.split("│", 1)[0] for line in self.text_of(read("t3", {"path": "a.txt"}, ctx=self.ctx())).split("\n")]
        self.assertEqual(after[0], before[0])
        self.assertEqual(after[2], before[2])
        self.assertNotEqual(after[1], before[1])

    def test_anchors_survive_a_restart(self):
        """The hash store is the only thing that outlives the process."""
        self.write_file("a.txt", "one\ntwo\nthree\n")
        read = self.tool("read")["execute"]
        before = [line.split("│", 1)[0] for line in self.text_of(read("t1", {"path": "a.txt"}, ctx=self.ctx())).split("\n")]
        self.tool("replace")["execute"](
            "t2",
            {"path": "a.txt", "remove_from": before[1], "remove_to": before[1], "text": "TWO CHANGED"},
            ctx=self.ctx(),
        )
        after = [line.split("│", 1)[0] for line in self.text_of(read("t3", {"path": "a.txt"}, ctx=self.ctx())).split("\n")]
        # A fresh registry means a fresh process: everything must come back from the store.
        self.ext.anchor_registry.reset_registry_for_tests()
        store = self.ext.hash_store
        with store._cache_lock:
            store._snapshot_cache.clear()
        restarted = [line.split("│", 1)[0] for line in self.text_of(read("t4", {"path": "a.txt"}, ctx=self.ctx())).split("\n")]
        self.assertEqual(restarted, after)


class AnchorUniquenessTest(ExtensionTestCase):
    """Anchors are the edit API; a collision would silently target the wrong line."""

    def setUp(self):
        super().setUp()
        self.read = self.tool("read")["execute"]

    def anchors_of(self, name):
        text = self.text_of(self.read("t", {"path": name}, ctx=self.ctx()))
        return [line.split("│", 1)[0] for line in text.split("\n") if "│" in line]

    def test_duplicate_lines_in_one_file_get_distinct_anchors(self):
        self.write_file("dup.txt", "\n".join(["same"] * 200) + "\n")
        anchors = self.anchors_of("dup.txt")
        self.assertEqual(len(anchors), 200)
        self.assertEqual(len(set(anchors)), 200)

    def test_the_same_line_in_many_files_stays_unique(self):
        for index in range(20):
            self.write_file(f"f{index:02d}.txt", "shared line\n" * 5)
        seen = set()
        for index in range(20):
            for anchor in self.anchors_of(f"f{index:02d}.txt"):
                self.assertNotIn(anchor, seen, "an anchor was reused across files")
                seen.add(anchor)

    def test_anchors_stay_unique_across_a_run_of_edits(self):
        self.write_file("run.txt", "\n".join(f"line {i}" for i in range(60)) + "\n")
        anchors = self.anchors_of("run.txt")
        for index in range(0, 60, 7):
            self.tool("replace")["execute"](
                f"e{index}",
                {
                    "path": "run.txt",
                    "remove_from": anchors[index],
                    "remove_to": anchors[index],
                    "text": f"edited {index}",
                },
                ctx=self.ctx(),
            )
        after = self.anchors_of("run.txt")
        self.assertEqual(len(after), 60)
        self.assertEqual(len(set(after)), 60)
        # Untouched lines keep their anchor.
        for index in range(60):
            if index % 7:
                self.assertEqual(after[index], anchors[index])

    def test_every_anchor_is_a_valid_table_entry(self):
        from hashline_under_test.hashline import alphabet

        self.write_file("valid.txt", "a\nb\nc\n")
        for anchor in self.anchors_of("valid.txt"):
            self.assertRegex(anchor, r"^[a-z]{5}$")
            table = alphabet._load_table()
            self.assertIn(anchor, table)
if __name__ == "__main__":
    unittest.main()