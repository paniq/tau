"""TUI renderers for the hashline tools: call lines, diffs, previews and errors.

The node build renders these through its component system; the port returns styled
strings the host puts in the transcript. The expected shapes come from a PTY capture
of tau-node running the original TypeScript extension.
"""

import unittest

from tau.tui.theme import load_theme, visible_width

from .helpers import ExtensionTestCase


def text_result(text, details=None):
    class Block:
        def __init__(self, text):
            self.text = text
            self.type = "text"

    class Result:
        def __init__(self, content, details):
            self.content = content
            self.details = details

    return Result([Block(text)], details)


class EditCallTest(ExtensionTestCase):
    def setUp(self):
        super().setUp()
        self.theme = load_theme("dark")
        self.renderers = self.ext.renderers

    def plain(self, styled):
        from tau.tui.tree import _ESCAPE_RE

        return _ESCAPE_RE.sub("", styled)

    def test_shows_the_tool_name_and_path(self):
        line = self.renderers.render_edit_call("replace", {"path": "a.txt"}, self.theme)
        self.assertEqual(self.plain(line), "replace a.txt")

    def test_falls_back_to_the_anchor_range_without_a_path(self):
        line = self.renderers.render_edit_call("replace", {"remove_from": "abcde", "remove_to": "fghij"}, self.theme)
        self.assertEqual(self.plain(line), "replace abcde→fghij")

    def test_single_anchor_form(self):
        line = self.renderers.render_edit_call("insert", {"anchor": "abcde"}, self.theme)
        self.assertEqual(self.plain(line), "insert abcde")

    def test_replace_match_and_transfer_forms(self):
        match = self.renderers.render_edit_call(
            "replace_match", {"replace_from": "abcde", "replace_to": "fghij"}, self.theme
        )
        self.assertEqual(self.plain(match), "replace_match abcde→fghij")
        transfer = self.renderers.render_edit_call("copy", {"source_from": "abcde", "anchor": "fghij"}, self.theme)
        self.assertEqual(self.plain(transfer), "copy abcde→fghij")

    def test_nothing_to_show(self):
        self.assertEqual(self.plain(self.renderers.render_edit_call("replace", {}, self.theme)), "replace ...")

    def test_tolerates_non_dict_arguments(self):
        self.assertEqual(self.plain(self.renderers.render_edit_call("replace", None, self.theme)), "replace ...")

    def test_resolves_the_file_behind_bare_anchors(self):
        """The edit tools accept anchors with no path; the call line still names the file."""
        self.write_file("a.txt", "alpha\nbeta\n")
        read = self.tool("read")["execute"]
        served = self.text_of(read("t1", {"path": "a.txt"}, ctx=self.ctx())).split("\n")
        anchor = served[0].split("│", 1)[0]
        line = self.renderers.render_edit_call("replace", {"remove_from": anchor, "remove_to": anchor}, self.theme)
        self.assertIn("a.txt", self.plain(line))


class EditResultTest(ExtensionTestCase):
    def setUp(self):
        super().setUp()
        self.theme = load_theme("dark")
        self.renderers = self.ext.renderers

    def plain(self, lines):
        from tau.tui.tree import _ESCAPE_RE

        return [_ESCAPE_RE.sub("", line) for line in lines]

    def test_diff_lines_are_numbered_and_colored(self):
        diff = "  atsux│alpha\n-aaaac│beta\n+zzzzz│BETA\n  danww│gamma"
        numbers = [1, 2, 2, 3]
        result = text_result("ignored", {"diff": diff, "diffLineNumbers": numbers})
        lines = self.plain(self.renderers.render_edit_result(result, self.theme, {}))
        self.assertEqual(lines[0], "ignored")
        self.assertEqual(lines[1], "")
        self.assertEqual(lines[2], "1 │   atsux│alpha")
        self.assertEqual(lines[3], "2 │ -aaaac│beta")
        self.assertEqual(lines[4], "2 │ +zzzzz│BETA")
        self.assertEqual(lines[5], "3 │   danww│gamma")
    def test_gutter_width_follows_the_largest_line_number(self):
        diff = "-aaaac│one\n+zzzzz│two"
        result = text_result("x", {"diff": diff, "diffLineNumbers": [100, 100]})
        lines = self.plain(self.renderers.render_edit_result(result, self.theme, {}))
        self.assertTrue(lines[2].startswith("100 │ -"))

    def test_diff_without_line_numbers_is_shown_as_is(self):
        diff = "-aaaac│one\n+zzzzz│two"
        result = text_result("x", {"diff": diff})
        lines = self.plain(self.renderers.render_edit_result(result, self.theme, {}))
        self.assertEqual(lines[2], "-aaaac│one")

    def test_preview_is_capped_and_reports_the_rest(self):
        diff = "\n".join(f"-aaaac│line {i}" for i in range(30))
        numbers = [i + 1 for i in range(30)]
        result = text_result("x", {"diff": diff, "diffLineNumbers": numbers})
        lines = self.plain(self.renderers.render_edit_result(result, self.theme, {}))
        self.assertEqual(len(lines), self.renderers.RESULT_PREVIEW_LINES + 3)
        self.assertIn("14 more diff lines", lines[-1])

    def test_expanded_shows_up_to_forty_lines(self):
        diff = "\n".join(f"-aaaac│line {i}" for i in range(30))
        result = text_result("x", {"diff": diff})
        lines = self.plain(self.renderers.render_edit_result(result, self.theme, {"expanded": True}))
        self.assertEqual(len(lines), 32)

    def test_warnings_render_after_the_diff(self):
        result = text_result("x", {"diff": "-aaaac│one", "warnings": ["[W_STUFF] careful"]})
        lines = self.plain(self.renderers.render_edit_result(result, self.theme, {}))
        self.assertEqual(lines, ["x", "", "-aaaac│one", "", "Warnings:", "[W_STUFF] careful"])

    def test_the_echoed_diff_does_not_swallow_the_summary(self):
        """Edit results now carry anchor rows; the summary line still renders above the diff."""
        text = (
            "Successfully replaced in a.txt. Added 1 line(s), removed 1 line(s).\n\n"
            "Diff (- removed, + added, space unchanged):\n"
            "  atsux│alpha\n-aaaac│beta\n+zzzzz│BETA"
        )
        result = text_result(text, {"diff": "  atsux│alpha\n-aaaac│beta\n+zzzzz│BETA", "diffLineNumbers": [1, 2, 2]})
        lines = self.plain(self.renderers.render_edit_result(result, self.theme, {}))
        self.assertEqual(lines[0], "Successfully replaced in a.txt. Added 1 line(s), removed 1 line(s).")
        self.assertEqual(lines[2], "1 │   atsux│alpha")
        # The echoed rows are not drawn a second time.
        self.assertEqual(sum(1 for line in lines if "atsux" in line), 1)
    def test_errors_render_the_message_only(self):
        result = text_result("[E_STALE_ANCHOR] gone", {"diff": "-aaaac│one"})
        lines = self.plain(self.renderers.render_edit_result(result, self.theme, {"isError": True}))
        self.assertEqual(lines, ["", "[E_STALE_ANCHOR] gone"])

    def test_plain_text_falls_back_to_the_output_style(self):
        result = text_result("one\ntwo")
        lines = self.plain(self.renderers.render_edit_result(result, self.theme, {}))
        self.assertEqual(lines, ["one", "two"])

    def test_empty_result_renders_nothing(self):
        self.assertEqual(self.renderers.render_edit_result(text_result(""), self.theme, {}), [])

    def test_queued_batch_member_says_so(self):
        result = text_result("[batch 1] edit 1/3 queued.", {"batch": {"id": 1, "size": 3, "last": False}})
        lines = self.plain(self.renderers.render_edit_result(result, self.theme, {}))
        self.assertEqual(lines, ["In batch 1 (queued)"])

    def test_last_batch_member_renders_its_diff(self):
        result = text_result(
            "[batch 1: 2 edit(s) applied as one]\n  abcde│one",
            {"diff": "  abcde│one", "diffLineNumbers": [1], "batch": {"size": 2, "last": True}},
        )
        lines = self.plain(self.renderers.render_edit_result(result, self.theme, {}))
        self.assertEqual(lines, ["1 │   abcde│one"])


class ReadAndGrepResultTest(ExtensionTestCase):
    def setUp(self):
        super().setUp()
        self.theme = load_theme("dark")
        self.renderers = self.ext.renderers

    def plain(self, lines):
        from tau.tui.tree import _ESCAPE_RE

        return [_ESCAPE_RE.sub("", line) for line in lines]

    def test_read_stays_collapsed_unless_expanded(self):
        result = text_result("atsux│alpha\nbyneg│beta")
        self.assertEqual(self.renderers.render_read_result(result, self.theme, {}), [])
        lines = self.plain(self.renderers.render_read_result(result, self.theme, {"expanded": True}))
        self.assertEqual(lines, ["1 │ atsux│alpha", "2 │ byneg│beta"])

    def test_read_numbers_from_the_offset(self):
        result = text_result("atsux│gamma", details={"offset": 7})
        lines = self.plain(self.renderers.render_read_result(result, self.theme, {"expanded": True}))
        self.assertEqual(lines, ["7 │ atsux│gamma"])

    def test_read_error_has_no_blank_line(self):
        result = text_result("[E_NOT_FOUND] nope")
        lines = self.plain(self.renderers.render_read_result(result, self.theme, {"isError": True}))
        self.assertEqual(lines, ["[E_NOT_FOUND] nope"])

    def test_grep_previews_sixteen_rows(self):
        rows = "\n".join("=== a.txt ===" if i == 0 else f"{i}:│abcde│line {i}" for i in range(25))
        result = text_result(rows)
        lines = self.plain(self.renderers.render_grep_result(result, self.theme, {}))
        self.assertEqual(len(lines), self.renderers.GREP_PREVIEW_LINES + 1)
        self.assertIn("9 more grep lines", lines[-1])
        self.assertIn("ctrl+o", lines[-1])

    def test_grep_expanded_shows_everything(self):
        result = text_result("1:│abcde│one\n2:│fghij│two")
        lines = self.plain(self.renderers.render_grep_result(result, self.theme, {"expanded": True}))
        self.assertEqual(lines, ["1:│abcde│one", "2:│fghij│two"])

    def test_grep_highlights_the_pattern(self):
        result = text_result("1:│abcde│the needle here")
        lines = self.renderers.render_grep_result(
            result, self.theme, {"args": {"pattern": "needle"}}
        )
        styled = lines[0]
        self.assertIn("needle", styled)
        from tau.tui.theme import load_theme

        accent = load_theme("dark").colors["accent"]
        self.assertIn(f"38;2;{accent[0]};{accent[1]};{accent[2]}m", styled)

    def test_grep_literal_pattern_is_escaped(self):
        result = text_result("1:│abcde│a.b here")
        lines = self.renderers.render_grep_result(
            result, self.theme, {"args": {"pattern": "a.b", "literal": True}}
        )
        from tau.tui.theme import load_theme

        accent = load_theme("dark").colors["accent"]
        self.assertIn(f"38;2;{accent[0]};{accent[1]};{accent[2]}m", lines[0])

    def test_grep_error(self):
        result = text_result("[E_NOT_FOUND] nope")
        lines = self.plain(self.renderers.render_grep_result(result, self.theme, {"isError": True}))
        self.assertEqual(lines, ["", "[E_NOT_FOUND] nope"])

class RenderedWidthTest(ExtensionTestCase):
    """Renderer output must not exceed the terminal it is drawn in."""

    def test_diff_rows_stay_within_the_column_budget(self):
        theme = load_theme("dark")
        diff = "\n".join(f"-aaaac│{'x' * 60}" for i in range(5))
        numbers = [i + 1 for i in range(5)]
        result = text_result("x", {"diff": diff, "diffLineNumbers": numbers})
        for line in self.ext.renderers.render_edit_result(result, theme, {}):
            self.assertLessEqual(visible_width(line), 200)


if __name__ == "__main__":
    unittest.main()