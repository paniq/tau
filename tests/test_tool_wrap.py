import re
import unittest

from tau.tui.app import _wrap_tool_line


class WrapToolLineTest(unittest.TestCase):
    def test_short_line_is_untouched(self):
        self.assertEqual(_wrap_tool_line("$ echo hi", 40), ["$ echo hi"])

    def test_wraps_over_words(self):
        line = "$ echo " + "word " * 20 + "END"
        lines = _wrap_tool_line(line.strip(), 30)
        self.assertGreater(len(lines), 1)
        for part in lines:
            self.assertLessEqual(len(part), 30)
        self.assertEqual(" ".join(lines), line.strip())

    def test_overlong_plain_token_is_broken(self):
        lines = _wrap_tool_line("x" * 100, 30)
        self.assertEqual("".join(lines), "x" * 100)
        self.assertEqual(len(lines), 4)

    def test_overlong_styled_token_is_broken_with_escapes_intact(self):
        line = "\x1b[31m" + "y" * 100 + "\x1b[0m"
        lines = _wrap_tool_line(line, 30)
        self.assertEqual(len(lines), 4)
        self.assertTrue(lines[0].startswith("\x1b[31m"))
        self.assertTrue(lines[-1].endswith("\x1b[0m"))
        joined = "".join(lines)
        self.assertEqual(re.findall(r"\x1b\[[\x20-\x2f]*[\x30-\x3f]*[@-~]", joined),
                         ["\x1b[31m", "\x1b[0m"])

    def test_escapes_survive_a_wrap(self):
        line = "\x1b[1mread\x1b[0m " + "/".join(["a" * 10] * 6)
        lines = _wrap_tool_line(line, 30)
        self.assertGreater(len(lines), 1)
        self.assertEqual(lines[0], "\x1b[1mread\x1b[0m")


if __name__ == "__main__":
    unittest.main()