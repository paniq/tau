"""Tests for the edit-fidelity hint layer (port of src/edit-fidelity.ts)."""

import unittest

from .helpers import ExtensionTestCase


class EditFidelityTest(ExtensionTestCase):
    def _module(self, name):
        import importlib

        return importlib.import_module(f"hashline_under_test.{name}")

    def setUp(self):
        super().setUp()
        self.fidelity = self._module("edit_fidelity")

    def hints(self, original, result, spans, original_hashes=None, result_hashes=None, **options):
        opts = {"resultHashes": result_hashes}
        opts.update(options)
        return self.fidelity.fidelity_hints(original, result, spans, original_hashes, opts)

    def test_no_spans_no_hints(self):
        self.assertEqual(self.hints("a\n", "b\n", None), [])
        self.assertEqual(self.hints("a\n", "b\n", []), [])

    def test_hidden_char_hint(self):
        # NBSP vanishes from the replaced line; the new line is not the old
        # line minus the char, so it is not a deliberate fix.
        # NBSP vanishes from the replaced line; the new line keeps no
        # space-class character, so there is nothing to substitute.
        original = "let\u00a0x=1\n"
        result = "letXx=2\n"
        hints = self.hints(
            original,
            result,
            [{"start": 0, "end": 0, "replacementCount": 1}],
            ["abcde"],
            ["fghij"],
        )
        self.assertEqual(len(hints), 1)
        self.assertIn("[H_UNICODE_LOST] fghij│ missing \"\\u00a0\"", hints[0])
        self.assertIn("the replaced row had it at col 4", hints[0])

    def test_deliberate_char_fix_is_silent(self):
        # Removing the NBSP entirely leaves the old line minus the char:
        # the reference treats that as a deliberate fix, not damage.
        original = "x = a\u00a0b\n"
        result = "x = ab\n"
        hints = self.hints(
            original,
            result,
            [{"start": 0, "end": 0, "replacementCount": 1}],
            ["abcde"],
            ["fghij"],
        )
        self.assertEqual(hints, [])

    def test_swapped_char_hint(self):
        # NBSP replaced by an ASCII space inside a changed line: reported as
        # a lookalike swap rather than a loss.
        original = "x = a\u00a0b\n"
        result = "x = a b = 2\n"
        hints = self.hints(
            original,
            result,
            [{"start": 0, "end": 0, "replacementCount": 1}],
            ["abcde"],
            ["fghij"],
        )
        self.assertEqual(len(hints), 1)
        self.assertIn("[H_UNICODE_SWAPPED] fghij│ has \"\\u0020\" at col 6", hints[0])
        self.assertIn("expected \"\\u00a0\"", hints[0])

    def test_trailing_whitespace_hint(self):
        original = "abc   \n"
        result = "abc\n"
        hints = self.hints(
            original,
            result,
            [{"start": 0, "end": 0, "replacementCount": 1}],
            ["abcde"],
            ["fghij"],
        )
        self.assertEqual(len(hints), 1)
        self.assertEqual(
            hints[0],
            '[H_TRAILING_WHITESPACE] 0 trailing whitespace characters at col 4; abcde│ had 3.',
        )

    def test_trailing_whitespace_only_when_content_canon_equal(self):
        # Content actually changed, so no trailing-whitespace hint.
        original = "abc   \n"
        result = "abc!\n"
        hints = self.hints(
            original,
            result,
            [{"start": 0, "end": 0, "replacementCount": 1}],
            ["abcde"],
            ["fghij"],
        )
        self.assertEqual(hints, [])

    def test_indent_mismatch_hint_via_call_head(self):
        original = "    foo(1)\nbar = 2\n"
        result = "foo(1)\nbar = 2\n"
        hints = self.hints(
            original,
            result,
            [{"start": 0, "end": 0, "replacementCount": 1}],
            ["abcde", "fghij"],
            ["klmno", "pqrst"],
        )
        self.assertEqual(len(hints), 1)
        self.assertEqual(
            hints[0],
            "[H_INDENT_MISMATCH] new line klmno│ has 0 leading whitespace characters; "
            "neighboring line abcde│ has 4.",
        )

    def test_indent_hints_disabled_for_copy(self):
        original = "    foo(1)\nbar = 2\n"
        result = "foo(1)\nbar = 2\n"
        hints = self.hints(
            original,
            result,
            [{"start": 0, "end": 0, "replacementCount": 1}],
            ["abcde", "fghij"],
            ["klmno", "pqrst"],
            indentHints=False,
        )
        self.assertEqual(hints, [])

    def test_separator_lost_hint(self):
        original = "a\n\nb\nc\n"
        result = "a\nb\nc\n"
        hints = self.hints(
            original,
            result,
            [{"start": 1, "end": 1, "replacementCount": 0}],
            ["aaaaa", "bbbbb", "ccccc", "ddddd"],
        )
        self.assertEqual(len(hints), 1)
        self.assertEqual(
            hints[0],
            "[H_SEPARATOR_LOST] deletion removed 1 blank line between aaaaa│ and ccccc│.",
        )

    def test_separator_moved_hint_on_carry_insert(self):
        # Insert after "a" with the anchor line carried: the blank separator
        # below "a" was displaced by the payload.
        original = "a\n\nb\n"
        result = "a\nx\ny\n\nb\n"
        hints = self.hints(
            original,
            result,
            [{"start": 0, "end": 0, "replacementCount": 3, "carry": 0}],
            ["aaaaa", "bbbbb", "ccccc"],
            None,
            separatorMoved=True,
        )
        self.assertEqual(len(hints), 1)
        self.assertEqual(
            hints[0],
            "[H_SEPARATOR_MOVED] blank separator below aaaaa│ was displaced; "
            "add a blank line after aaaaa│ if unintended.",
        )

    def test_max_three_hints(self):
        original = "a\u00a0b\u00a0c\u00a0d\n" + "z" * 20 + "\n"
        result = "aXbXcXd\n" + "z" * 20 + "\n"
        # Three NBSPs lost in one line: only the first character class is
        # reported, once per distinct character.
        hints = self.hints(
            original,
            result,
            [{"start": 0, "end": 0, "replacementCount": 1}],
            ["aaaaa"],
            ["bbbbb"],
        )
        self.assertLessEqual(len(hints), 3)

    def test_annotate_literal_escape_hint_adds_locations(self):
        hint = '[H_LITERAL_ESCAPE] inserted line: "\\n" written as literal text'
        result = 's = "a\\nb"\n'
        annotated = self.fidelity.annotate_literal_escape_hints(
            [hint], result, [{"start": 0, "end": 0, "replacementCount": 1}], ["abcde"]
        )
        self.assertEqual(
            annotated,
            ['[H_LITERAL_ESCAPE] inserted line: "\\n" written as literal text (abcde│ col 7).'],
        )

    def test_annotate_literal_escape_hint_many_rows(self):
        hint = '[H_LITERAL_ESCAPE] inserted line: "\\n" written as literal text'
        result = 'a = "\\n"\nb = "\\n"\nc = "\\n"\nd = "\\n"\n'
        spans = [{"start": 0, "end": 0, "replacementCount": 4}]
        annotated = self.fidelity.annotate_literal_escape_hints([hint], result, spans, ["a", "b", "c", "d"])
        self.assertEqual(
            annotated,
            ['[H_LITERAL_ESCAPE] inserted line: "\\n" written as literal text on 4 rows; undo_last_change if unintended.'],
        )

    def test_dedupe_suppresses_matching_unicode_lost_hint(self):
        hints = [
            '[H_LITERAL_ESCAPE] inserted line: "\\n" written as literal text (abcde│ col 6).',
            '[H_UNICODE_LOST] abcde│ missing "\\n"; the replaced row had it at col 3.',
        ]
        deduped = self.fidelity.dedupe_literal_escape_hints(hints)
        self.assertEqual(deduped, [hints[0]])


class BuildChangedFidelityTest(ExtensionTestCase):
    """build_changed must run the fidelity pass over the edit."""

    def _module(self, name):
        import importlib

        return importlib.import_module(f"hashline_under_test.{name}")

    def test_build_changed_embeds_fidelity_hints(self):
        response = self._module("response")
        text, details = response.build_changed(
            "a.txt",
            "let\u00a0x=1\n",
            ["abcde"],
            "letXx=2\n",
            ["fghij"],
            [],
            "snap1",
            {"edits_attempted": 1, "noop_edits_count": 0, "added_lines": 0, "removed_lines": 0},
            spans=[{"start": 0, "end": 0, "replacementCount": 1}],
        )
        self.assertIn("Successfully replaced in a.txt.", text)
        self.assertIn("Hints:", text)
        self.assertIn("[H_UNICODE_LOST]", text)
        self.assertEqual(len(details["hints"]), 1)
        self.assertIn("[H_UNICODE_LOST]", details["hints"][0])

    def test_build_changed_without_fidelity_issues(self):
        response = self._module("response")
        text, details = response.build_changed(
            "a.txt",
            "x = 1\n",
            ["abcde"],
            "x = 2\n",
            ["fghij"],
            [],
            "snap1",
            {"edits_attempted": 1, "noop_edits_count": 0, "added_lines": 0, "removed_lines": 0},
            spans=[{"start": 0, "end": 0, "replacementCount": 1}],
        )
        self.assertIn("Successfully replaced in a.txt.", text)
        self.assertNotIn("Hints:", text)
        self.assertNotIn("hints", details)

    def test_build_changed_verb_defaults(self):
        # separatorMoved defaults on for inserted, indentHints off for copied.
        response = self._module("response")
        _, details = response.build_changed(
            "a.txt",
            "    foo(1)\n",
            ["abcde"],
            "foo(1)\n",
            ["fghij"],
            [],
            "snap1",
            {"edits_attempted": 1, "noop_edits_count": 0, "added_lines": 0, "removed_lines": 0},
            spans=[{"start": 0, "end": 0, "replacementCount": 1}],
            verb="copied",
        )
        # No crash and no fidelity hints for this clean edit under any verb.
        self.assertNotIn("hints", details)


if __name__ == "__main__":
    unittest.main()