"""How a truncated bash result is displayed.

The model's copy of the output carries a footer naming the file the full output went to. The
display drops that footer and states the same facts as one warning line, so the fact appears
once. Both halves are ported from the reference's shell renderer.
"""

import unittest
from types import SimpleNamespace

from tau.tui.app import TranscriptRenderer
from tau.tui.theme import load_theme

FOOTER = "\n\n[Showing lines 19310-20000 of 20000 (50.0KB limit). Full output: /tmp/x.log]"


def result(text, details):
    return SimpleNamespace(
        content=[SimpleNamespace(type="text", text=text)],
        details=details,
        durationMs=None,
        isError=False,
    )


def render(text, details, expanded=False):
    renderer = TranscriptRenderer(load_theme("dark"))
    renderer.expanded = expanded
    renderer.extension_host = None
    return renderer._format_tool_result_lines("bash", {}, result(text, details))


def plain(lines):
    import re
    return [re.sub(r"\x1b\[[0-9;]*m", "", line) for line in lines]


class BashTruncationRenderTest(unittest.TestCase):
    DETAILS = {
        "truncation": {"truncated": True, "truncatedBy": "bytes", "outputLines": 691,
                       "totalLines": 20000, "maxBytes": 51200},
        "fullOutputPath": "/tmp/x.log",
    }

    def test_the_footer_is_replaced_by_one_warning_line(self):
        lines = plain(render("line one\nline two" + FOOTER, self.DETAILS))
        self.assertFalse(any("Showing lines" in line for line in lines), lines)
        warnings = [line for line in lines if line.startswith("[")]
        self.assertEqual(warnings, ["[Full output: /tmp/x.log. Truncated: 691 lines shown (50.0KB limit)]"])

    def test_the_output_survives_the_strip(self):
        lines = plain(render("line one\nline two" + FOOTER, self.DETAILS))
        self.assertIn("line two", lines)

    def test_a_footer_with_nothing_to_match_is_left_alone(self):
        # No path and no error means no marker, so the strip has nothing to look for.
        details = {"truncation": {"truncated": True, "truncatedBy": "bytes", "outputLines": 5,
                                  "totalLines": 9}}
        text = "line one\nline two\n\n[Showing lines 5-9 of 9. Full output: unavailable]"
        lines = plain(render(text, details))
        self.assertTrue(any("Showing lines" in line for line in lines), lines)
        self.assertIn("[Truncated: 5 lines shown (50.0KB limit)]", lines)

    def test_a_line_limit_says_so_in_words(self):
        details = {"truncation": {"truncated": True, "truncatedBy": "lines", "outputLines": 2000,
                                  "totalLines": 5000}, "fullOutputPath": "/tmp/x.log"}
        lines = plain(render("x\n" + FOOTER, details))
        self.assertIn("[Full output: /tmp/x.log. Truncated: showing 2000 of 5000 lines]", lines)

    def test_an_ordinary_result_gets_no_warning(self):
        lines = plain(render("hello", None))
        self.assertFalse(any(line.startswith("[") for line in lines), lines)


if __name__ == "__main__":
    unittest.main()