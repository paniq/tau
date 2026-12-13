"""Tests for the commit-layer guards ported from commit.ts: the pre-edit
snapshot, the byte-limit assert, the fileStateSinceRead check, undo
persistence and undo-restore-on-write-failure."""

import os
import unittest

from .helpers import ExtensionTestCase


class CommitLayerTest(ExtensionTestCase):
    def _module(self, name):
        import importlib

        return importlib.import_module(f"hashline_under_test.{name}")

    def setUp(self):
        super().setUp()
        self.replace = self._module("tools.replace")
        self.snapshot = self._module("pre_edit_snapshot")
        self.store_mod = self._module("hash_store")

    def tearDown(self):
        self.snapshot.clear_pre_edit_snapshots()
        super().tearDown()

    def identity_of(self, path):
        st = os.stat(path)
        return {
            "dev": st.st_dev,
            "ino": st.st_ino,
            "mtimeMs": int(st.st_mtime * 1000),
            "size": st.st_size,
        }

    def make_pipe(self, path, original, result, hashes=None):
        absolute = os.path.join(self.cwd, path)
        return {
            "path": path,
            "originalNormalized": original,
            "originalSeparators": ["\n"] * original.count("\n"),
            "originalHashes": hashes or ["aaaaa"],
            "result": result,
            "bom": "",
            "originalEnding": "\n",
            "identity": self.identity_of(absolute),
            "warnings": [],
        }

    def commit(self, pipe, path="a.txt"):
        absolute = os.path.join(self.cwd, path)
        return self.replace.commit_edit(
            pipe, absolute, os.path.realpath(absolute), None, [], None
        )

    def test_file_state_since_read(self):
        path = self.write_file("a.txt", "hello\n")
        resolved = os.path.realpath(path)
        self.assertEqual(self.replace.file_state_since_read(resolved, "a.txt", "hello\n"), "unchanged")
        self.write_file("a.txt", "changed\n")
        self.assertEqual(self.replace.file_state_since_read(resolved, "a.txt", "hello\n"), "changed")
        os.remove(path)
        self.assertEqual(self.replace.file_state_since_read(resolved, "a.txt", "hello\n"), "deleted")

    def test_commit_happy_path_records_snapshot_and_undo(self):
        self.write_file("a.txt", "a\n")
        pipe = self.make_pipe("a.txt", "a\n", "b\n")
        result = self.commit(pipe)
        text = "".join(block.text for block in result.content)
        self.assertIn("Successfully replaced in a.txt.", text)
        self.assertEqual(self.read_file("a.txt"), "b\n")

        resolved = os.path.realpath(os.path.join(self.cwd, "a.txt"))
        snap = self.snapshot.pre_edit_snapshot_for(resolved)
        self.assertIsNotNone(snap)
        self.assertEqual(snap["normalized"], "a\n")
        self.assertEqual(snap["fileHashes"], ["aaaaa"])

        store = self.store_mod.load_hash_store()
        undo = self.store_mod.get_undo_entry(store, resolved)
        self.assertIsNotNone(undo)
        self.assertEqual(undo["content"], "a\n")
        self.assertEqual(undo["resultContent"], "b\n")

    def test_commit_aborts_when_file_deleted(self):
        path = self.write_file("a.txt", "a\n")
        pipe = self.make_pipe("a.txt", "a\n", "b\n")
        os.remove(path)
        with self.assertRaises(ValueError) as caught:
            self.commit(pipe)
        self.assertIn("E_OP_ABORTED", str(caught.exception))
        self.assertIn("deleted", str(caught.exception))
        self.assertFalse(os.path.exists(path))

    def test_commit_aborts_when_file_changed(self):
        path = self.write_file("a.txt", "a\n")
        pipe = self.make_pipe("a.txt", "a\n", "b\n")
        # External writer replaces the content after the pipeline ran.
        with open(path, "w", encoding="utf-8", newline="") as handle:
            handle.write("externally changed\n")
        with self.assertRaises(ValueError) as caught:
            self.commit(pipe)
        self.assertIn("E_OP_ABORTED", str(caught.exception))
        self.assertIn("changed", str(caught.exception))
        self.assertEqual(self.read_file("a.txt"), "externally changed\n")

    def test_commit_restores_previous_undo_on_write_failure(self):
        self.write_file("a.txt", "a\n")
        resolved = os.path.realpath(os.path.join(self.cwd, "a.txt"))
        store = self.store_mod.load_hash_store()
        previous = {
            "content": "prev\n",
            "bom": "",
            "ending": "\n",
            "hashes": ["bbbbb"],
            "resultContent": "prev2\n",
        }
        self.store_mod.upsert_undo(store, resolved, previous)

        def boom(*args, **kwargs):
            raise OSError("disk on fire")

        self.addCleanup(setattr, self.replace, "write_atomic", self.replace.write_atomic)
        self.replace.write_atomic = boom
        pipe = self.make_pipe("a.txt", "a\n", "b\n")
        with self.assertRaises(OSError):
            self.commit(pipe)
        restored = self.store_mod.get_undo_entry(store, resolved)
        self.assertEqual(restored["content"], "prev\n")
        self.assertEqual(restored["resultContent"], "prev2\n")

    def test_commit_deletes_undo_entry_on_write_failure_without_previous(self):
        self.write_file("a.txt", "a\n")
        resolved = os.path.realpath(os.path.join(self.cwd, "a.txt"))
        store = self.store_mod.load_hash_store()

        def boom(*args, **kwargs):
            raise OSError("disk on fire")

        self.addCleanup(setattr, self.replace, "write_atomic", self.replace.write_atomic)
        self.replace.write_atomic = boom
        pipe = self.make_pipe("a.txt", "a\n", "b\n")
        with self.assertRaises(OSError):
            self.commit(pipe)
        self.assertIsNone(self.store_mod.get_undo_entry(store, resolved))

    def test_commit_undo_unavailable(self):
        self.write_file("a.txt", "a\n")

        def boom(*args, **kwargs):
            raise OSError("store locked")

        self.addCleanup(setattr, self.store_mod, "upsert_undo", self.store_mod.upsert_undo)
        self.store_mod.upsert_undo = boom
        pipe = self.make_pipe("a.txt", "a\n", "b\n")
        with self.assertRaises(ValueError) as caught:
            self.commit(pipe)
        self.assertIn("E_UNDO_UNAVAILABLE", str(caught.exception))
        # The write must not have happened.
        self.assertEqual(self.read_file("a.txt"), "a\n")

    def test_byte_limit_checked_before_write(self):
        self.write_file("a.txt", "a\n")

        def too_big(*args, **kwargs):
            raise ValueError("[E_FILE_TOO_LARGE] File is too large: a.txt")

        self.addCleanup(setattr, self.replace, "assert_byte_limit", self.replace.assert_byte_limit)
        self.replace.assert_byte_limit = too_big
        pipe = self.make_pipe("a.txt", "a\n", "b\n")
        with self.assertRaises(ValueError) as caught:
            self.commit(pipe)
        self.assertIn("E_FILE_TOO_LARGE", str(caught.exception))
        self.assertEqual(self.read_file("a.txt"), "a\n")

    def test_snapshot_record_get_clear(self):
        self.assertIsNone(self.snapshot.pre_edit_snapshot_for("/nope"))
        self.snapshot.record_pre_edit_snapshot({"absolutePath": "/x", "normalized": "x\n"})
        self.assertEqual(self.snapshot.pre_edit_snapshot_for("/x")["normalized"], "x\n")
        self.snapshot.clear_pre_edit_snapshots()
        self.assertIsNone(self.snapshot.pre_edit_snapshot_for("/x"))

    def test_plan_assistant_message_clears_snapshots(self):
        batch = self._module("batch")
        self.snapshot.record_pre_edit_snapshot({"absolutePath": "/x", "normalized": "x\n"})
        batch.plan_assistant_message({"role": "assistant", "content": []}, self.cwd)
        self.assertIsNone(self.snapshot.pre_edit_snapshot_for("/x"))


class CrossCopySnapshotTest(ExtensionTestCase):
    """A cross-file copy reuses the source's pre-edit snapshot when the
    model's anchors are all present in it."""

    def _module(self, name):
        import importlib

        return importlib.import_module(f"hashline_under_test.{name}")

    def setUp(self):
        super().setUp()
        self.copy_move = self._module("tools.copy_move")
        self.snapshot = self._module("pre_edit_snapshot")

    def tearDown(self):
        self.snapshot.clear_pre_edit_snapshots()
        super().tearDown()

    def test_copy_uses_snapshot_preload(self):
        self.write_file("s.txt", "one\ntwo\n")
        self.write_file("d.txt", "dest\n")
        read = self.tool("read")["execute"]
        copy = self.tool("copy")["execute"]

        source_text = "".join(b.text for b in read("t0", {"path": "s.txt"}, ctx=self.ctx()).content)
        dest_text = "".join(b.text for b in read("t1", {"path": "d.txt"}, ctx=self.ctx()).content)
        s_anchors = [line.split("│", 1)[0] for line in source_text.split("\n") if "│" in line]
        d_anchor = [line.split("│", 1)[0] for line in dest_text.split("\n") if "│" in line][0]
        self.assertEqual(len(s_anchors), 2)

        # A pre-edit snapshot of the source, as a previous commit would leave.
        resolved_source = os.path.realpath(os.path.join(self.cwd, "s.txt"))
        self.snapshot.record_pre_edit_snapshot(
            {
                "absolutePath": resolved_source,
                "normalized": "one\ntwo\n",
                "fileHashes": s_anchors,
            }
        )

        reads = []
        real_read = self.copy_move.read_norm_file

        def counting_read(path, cwd, options=None):
            reads.append(path)
            return real_read(path, cwd, options)

        self.addCleanup(setattr, self.copy_move, "read_norm_file", real_read)
        self.copy_move.read_norm_file = counting_read

        copy(
            "t2",
            {
                "source_from": s_anchors[0],
                "source_to": s_anchors[1],
                "anchor": d_anchor,
                "direction": "after",
            },
            ctx=self.ctx(),
        )

        self.assertFalse(any(p.endswith("s.txt") for p in reads), reads)
        self.assertIn("one", self.read_file("d.txt"))
        self.assertIn("two", self.read_file("d.txt"))

    def test_copy_without_snapshot_reads_source(self):
        self.write_file("s.txt", "one\ntwo\n")
        self.write_file("d.txt", "dest\n")
        read = self.tool("read")["execute"]
        copy = self.tool("copy")["execute"]

        source_text = "".join(b.text for b in read("t0", {"path": "s.txt"}, ctx=self.ctx()).content)
        dest_text = "".join(b.text for b in read("t1", {"path": "d.txt"}, ctx=self.ctx()).content)
        s_anchors = [line.split("│", 1)[0] for line in source_text.split("\n") if "│" in line]
        d_anchor = [line.split("│", 1)[0] for line in dest_text.split("\n") if "│" in line][0]

        reads = []
        real_read = self.copy_move.read_norm_file

        def counting_read(path, cwd, options=None):
            reads.append(path)
            return real_read(path, cwd, options)

        self.addCleanup(setattr, self.copy_move, "read_norm_file", real_read)
        self.copy_move.read_norm_file = counting_read

        copy(
            "t2",
            {
                "source_from": s_anchors[0],
                "source_to": s_anchors[1],
                "anchor": d_anchor,
                "direction": "after",
            },
            ctx=self.ctx(),
        )

        self.assertTrue(any(p.endswith("s.txt") for p in reads), reads)


if __name__ == "__main__":
    unittest.main()