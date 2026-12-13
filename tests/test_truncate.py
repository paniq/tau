"""Tool output limits: head/tail truncation and the streaming output accumulator.

Every tool result passes through here, so an off-by-one shows up as a missing or
duplicated line in front of the model.
"""

import os
import shutil
import tempfile
import unittest

from tau.coding_agent.tools import truncate as tr
from tau.coding_agent.tools.output_accumulator import OutputAccumulator


class TruncateHeadTest(unittest.TestCase):
    def test_short_content_passes_through(self):
        result = tr.truncate_head("one\ntwo\n")
        self.assertFalse(result.truncated)
        self.assertEqual(result.content, "one\ntwo\n")
        self.assertEqual(result.total_lines, 2)

    def test_line_limit_keeps_the_first_lines(self):
        content = "\n".join(f"line {i}" for i in range(10)) + "\n"
        result = tr.truncate_head(content, max_lines=3)
        self.assertTrue(result.truncated)
        self.assertEqual(result.truncated_by, "lines")
        self.assertEqual(result.content.split("\n")[:3], ["line 0", "line 1", "line 2"])
        self.assertEqual(result.output_lines, 3)

    def test_byte_limit_stops_before_exceeding(self):
        content = "\n".join("x" * 100 for _ in range(10))
        result = tr.truncate_head(content, max_bytes=250)
        self.assertTrue(result.truncated)
        self.assertEqual(result.truncated_by, "bytes")
        self.assertLessEqual(len(result.content.encode("utf-8")), 250)

    def test_a_first_line_over_the_byte_limit_yields_nothing(self):
        result = tr.truncate_head("y" * 500, max_bytes=100)
        self.assertTrue(result.truncated)
        self.assertTrue(result.first_line_exceeds_limit)
        self.assertEqual(result.content, "")

    def test_multibyte_content_is_measured_in_bytes(self):
        content = "é" * 100
        result = tr.truncate_head(content, max_bytes=10)
        self.assertTrue(result.first_line_exceeds_limit)
        self.assertEqual(result.total_bytes, 200)


class TruncateTailTest(unittest.TestCase):
    def test_keeps_the_last_lines(self):
        content = "\n".join(f"line {i}" for i in range(10))
        result = tr.truncate_tail(content, max_lines=3)
        self.assertTrue(result.truncated)
        self.assertEqual(result.content.split("\n")[-3:], ["line 7", "line 8", "line 9"])

    def test_short_content_is_untouched(self):
        result = tr.truncate_tail("one\ntwo\n")
        self.assertFalse(result.truncated)
        self.assertEqual(result.content, "one\ntwo\n")

    def test_a_partial_last_line_is_flagged(self):
        result = tr.truncate_tail("one\ntwo\npartial", max_lines=10, max_bytes=12)
        self.assertTrue(result.truncated)
        self.assertTrue(result.last_line_partial or result.truncated_by == "bytes")


class TruncateLineTest(unittest.TestCase):
    def test_clips_a_long_line(self):
        clipped = tr.truncate_line("x" * 5000)
        self.assertTrue(clipped["wasTruncated"])
        self.assertLess(len(clipped["text"]), 5000)
        self.assertIn("[truncated]", clipped["text"])

    def test_short_lines_are_kept(self):
        self.assertEqual(tr.truncate_line("short"), {"text": "short", "wasTruncated": False})


class OutputAccumulatorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tau-accum-")
        self._cwd = os.getcwd()
        os.chdir(self.tmp)
        self.accumulators = []

    def tearDown(self):
        for accumulator in self.accumulators:
            accumulator.close_temp_file()
        os.chdir(self._cwd)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def accumulator(self, **options):
        created = OutputAccumulator(**options)
        self.accumulators.append(created)
        return created

    def test_small_output_stays_in_memory(self):
        accumulator = self.accumulator()
        accumulator.append(b"hello\nworld\n")
        accumulator.finish()
        snapshot = accumulator.snapshot()
        self.assertFalse(snapshot.truncation.truncated)
        self.assertEqual(snapshot.truncation.content, "hello\nworld\n")
        self.assertIsNone(snapshot.full_output_file)

    def test_large_output_is_reported_truncated_and_keeps_the_tail(self):
        accumulator = self.accumulator(max_lines=10, max_bytes=1000)
        for index in range(500):
            accumulator.append(f"line {index}\n".encode())
        accumulator.finish()
        snapshot = accumulator.snapshot()
        self.assertTrue(snapshot.truncation.truncated)
        self.assertEqual(snapshot.truncation.total_lines, 500)
        self.assertIn("line 499", snapshot.truncation.content)
        self.assertNotIn("line 0\n", snapshot.truncation.content)

    def test_persisting_a_truncated_output_writes_a_file(self):
        accumulator = self.accumulator(max_lines=5, max_bytes=200)
        for index in range(200):
            accumulator.append(f"line {index}\n".encode())
        accumulator.finish()
        snapshot = accumulator.snapshot(persist_if_truncated=True)
        accumulator.close_temp_file()
        saved = snapshot.full_output_file
        self.assertEqual(saved.kind, "saved")
        with open(saved.path, "rb") as handle:
            body = handle.read()
        self.assertIn(b"line 199", body)
        self.assertIn(b"line 0", body)

    def test_multibyte_chunks_split_across_appends(self):
        accumulator = self.accumulator()
        data = "héllo ✓\n".encode("utf-8")
        for byte in data:
            accumulator.append(bytes([byte]))
        accumulator.finish()
        self.assertEqual(accumulator.snapshot().truncation.content, "héllo ✓\n")

    def test_appending_after_finish_is_an_error(self):
        accumulator = self.accumulator()
        accumulator.finish()
        with self.assertRaises(RuntimeError):
            accumulator.append(b"too late")


if __name__ == "__main__":
    unittest.main()