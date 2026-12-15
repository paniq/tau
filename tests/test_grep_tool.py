"""The grep tool against a real ripgrep.

ripgrep reports every file it cannot read on stderr; a tree with enough of those fills
the pipe buffer, and a child blocked writing stderr never closes stdout, so the two ends
of the pipe have to be read at the same time.
"""

import os
import shutil
import stat
import tempfile
import threading
import unittest

from tau.coding_agent.tools_manager import get_tool_path
from tau.coding_agent.tools.grep import create_grep_tool


def run_with_timeout(tool, params, seconds=30):
    """Run the tool on another thread so a deadlock shows up as a failure, not a hang."""
    outcome = {}

    def run():
        try:
            outcome["result"] = tool.execute("t1", params)
        except Exception as error:  # noqa: BLE001 - the test asserts on the message
            outcome["error"] = error

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(timeout=seconds)
    if thread.is_alive():
        raise AssertionError("grep did not finish within %ss" % seconds)
    if "error" in outcome:
        raise outcome["error"]
    return outcome["result"]


@unittest.skipIf(get_tool_path("rg") is None, "ripgrep is not available")
class GrepToolTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.tool = create_grep_tool(self.root)

    def write(self, name, text):
        path = os.path.join(self.root, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as handle:
            handle.write(text)
        return path

    def test_matches_come_back_with_paths_and_line_numbers(self):
        self.write("a.txt", "one\ntwo needle\nthree\n")
        result = run_with_timeout(self.tool, {"pattern": "needle"})
        self.assertIn("a.txt:2: two needle", result.content[0].text)

    def test_a_tree_of_unreadable_files_does_not_deadlock(self):
        # Each unreadable file costs ripgrep a stderr line; 2000 of them are well past
        # the 64KB pipe buffer, which is where the old read-after-loop deadlocked.
        for index in range(2000):
            path = self.write(f"unreadable-{index}.txt", "secret\n")
            os.chmod(path, 0)
        try:
            # ripgrep exits non-zero when it cannot read a file, so the tool reports its
            # stderr; the point of the test is that it comes back at all.
            with self.assertRaises(Exception) as caught:
                run_with_timeout(self.tool, {"pattern": "secret"})
            self.assertIn("Permission denied", str(caught.exception))
        finally:
            for index in range(2000):
                os.chmod(os.path.join(self.root, f"unreadable-{index}.txt"), stat.S_IRUSR | stat.S_IWUSR)

    def test_readable_files_are_still_searched(self):
        self.write("keep.txt", "needle here\n")
        result = run_with_timeout(self.tool, {"pattern": "needle"})
        self.assertIn("keep.txt:1", result.content[0].text)


if __name__ == "__main__":
    unittest.main()