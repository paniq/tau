"""Truncated command output.

Two things have to hold when a command writes more than the limit: the details tau keeps
alongside the result must survive JSON on the way to the session file and the model, and
the full output must stay reachable so the transcript can name the file it went to.
"""

import json
import os
import tempfile
import unittest

from tau.coding_agent.tools.bash import create_bash_tool
from tau.coding_agent.tools.output_accumulator import OutputAccumulator


def run_bash(command):
    tool = create_bash_tool(tempfile.gettempdir())
    return tool.execute("t1", {"command": command})


class BashTruncationTest(unittest.TestCase):
    def test_a_truncated_result_carries_json_serializable_details(self):
        # 20000 short lines is well past the 50KB limit.
        result = run_bash("seq 1 20000")
        self.assertIn("Showing lines", result.content[0].text)
        self.assertIsNotNone(result.details)
        json.dumps(result.details)

    def test_the_truncation_details_describe_the_cut(self):
        result = run_bash("seq 1 20000")
        truncation = result.details["truncation"]
        self.assertTrue(truncation["truncated"])
        self.assertLess(truncation["outputLines"], truncation["totalLines"])

    def test_the_transcript_names_the_file_the_full_output_went_to(self):
        result = run_bash("seq 1 20000")
        text = result.content[0].text
        self.assertIn("Full output: /", text)
        path = result.details.get("fullOutputPath")
        self.assertTrue(path and os.path.exists(path), path)
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        with open(path, "rb") as handle:
            self.assertIn(b"20000", handle.read())

    def test_a_short_command_is_not_marked_truncated(self):
        result = run_bash("echo hello")
        self.assertIsNone(result.details)
        self.assertIn("hello", result.content[0].text)


class TempFileStreamTest(unittest.TestCase):
    def test_a_closed_stream_still_reports_its_path(self):
        # close() releases the handle; the file on disk is still the full output.
        accumulator = OutputAccumulator(max_lines=5, max_bytes=100)
        accumulator.append(b"line one\n" * 20)
        accumulator.finish()
        snapshot = accumulator.snapshot(persist_if_truncated=True)
        accumulator.close_temp_file()
        after = accumulator.snapshot(persist_if_truncated=True)
        self.assertEqual(snapshot.full_output_file.kind, "saved")
        self.assertEqual(after.full_output_file.kind, "saved")
        self.assertEqual(snapshot.full_output_file.path, after.full_output_file.path)


if __name__ == "__main__":
    unittest.main()