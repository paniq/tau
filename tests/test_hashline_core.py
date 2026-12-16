"""Anchor assignment, parsing and edit application for hashline-edit-pro.

These cover the code where a silent bug corrupts files: the anchor alphabet, the
xxHash-to-anchor mapping, anchor parsing, and plan_edit/apply_edit.
"""

import unittest

from .helpers import ExtensionTestCase, load_extension


class AlphabetTest(unittest.TestCase):
    def setUp(self):
        self.alphabet = load_extension().hashline.alphabet

    def test_table_is_a_multiple_of_the_anchor_length(self):
        count = self.alphabet.anchor_count()
        table = self.alphabet._load_table()
        self.assertEqual(len(table), count * 5)
        self.assertGreater(count, 1_000_000)
        entries = {table[i * 5 : i * 5 + 5] for i in range(count)}
        self.assertEqual(len(entries), count, "anchors must be unique")
        for entry in entries:
            self.assertRegex(entry, r"^[a-z]{5}$")

    def test_is_valid_anchor_checks_length_and_letters(self):
        self.assertFalse(self.alphabet.is_valid_anchor("abcd"))
        self.assertFalse(self.alphabet.is_valid_anchor("abcdef"))
        self.assertFalse(self.alphabet.is_valid_anchor("abcd1"))
        self.assertTrue(self.alphabet.is_valid_anchor("abcda"))
        # Uppercase passes here on purpose: parse_hash_ref lowercases it and warns.
        self.assertTrue(self.alphabet.is_valid_anchor("ABCDA"))


class HasherTest(ExtensionTestCase):
    def setUp(self):
        super().setUp()
        self.hasher = self.ext.hashline.hasher

    def test_canon_strips_cr_and_trailing_spaces(self):
        self.assertEqual(self.hasher.canon("abc\r\n"), "abc")
        self.assertEqual(self.hasher.canon("  abc   "), "  abc")
        self.assertEqual(self.hasher.canon(""), "")

    def test_line_checksum_follows_xxh64_of_the_canonical_line(self):
        import xxhash

        expected = xxhash.xxh64_hexdigest(b"abc")
        self.assertEqual(self.hasher.line_checksum("abc  "), expected)
        self.assertEqual(self.hasher.line_checksum("abc\r\n"), expected)

    def test_very_long_lines_hash_only_the_first_source_bytes(self):
        limit = self.ext.constants.MAX_HASH_SOURCE_BYTES
        long_line = "x" * (limit * 3)
        self.assertEqual(
            self.hasher.line_checksum(long_line),
            self.hasher.line_checksum("x" * limit),
        )
        self.assertNotEqual(
            self.hasher.line_checksum("x" * limit),
            self.hasher.line_checksum("x" * (limit - 1)),
        )


class AnchorAssignmentTest(ExtensionTestCase):
    def setUp(self):
        super().setUp()
        self.hash_mod = self.ext.hashline.hash
        self.alphabet = self.ext.hashline.alphabet

    def test_every_line_gets_a_unique_five_letter_anchor(self):
        content = "\n".join(f"line {i}" for i in range(50)) + "\n"
        hashes = self.hash_mod._line_hashes_pure(content)
        self.assertEqual(len(hashes), 50)
        self.assertEqual(len(set(hashes)), 50)
        for anchor in hashes:
            self.assertRegex(anchor, r"^[a-z]{5}$")
            self.assertTrue(self.alphabet.is_valid_anchor(anchor))

    def test_base_index_is_xxh32_over_the_whole_anchor_space(self):
        import xxhash

        line = "the quick brown fox"
        digest = xxhash.xxh32_intdigest(line.encode("utf-8"), 0) & 0xFFFFFFFF
        expected_index = digest % self.hash_mod.HASH_SPACE
        hashes = self.hash_mod._line_hashes_pure(line + "\n")
        self.assertEqual(hashes[0], self.alphabet.anchor_at(expected_index))

    def test_anchors_reach_past_the_eighteenth_bit(self):
        """The old ``>> 14`` confined every anchor to the first 19% of the table."""
        lines = "\n".join(f"unique line {i}" for i in range(3000)) + "\n"
        hashes = self.hash_mod._line_hashes_pure(lines)
        self.assertEqual(len(set(hashes)), 3000)
        table = self.alphabet._load_table()
        self.assertGreater(max(table.index(anchor) // 5 for anchor in hashes), 262144)

    def test_identical_lines_get_different_anchors(self):
        hashes = self.hash_mod._line_hashes_pure("dup\ndup\ndup\n")
        self.assertEqual(len(set(hashes)), 3)

    def test_probe_stride_is_the_reference_collision_stride(self):
        self.assertEqual(self.hash_mod.HASH_PROBE_STRIDE, 836286)
    def test_anchor_vectors_are_stable(self):
        """Frozen anchors for tricky lines: empty, CR, trailing space, unicode, truncation."""

        limit = self.ext.constants.MAX_HASH_SOURCE_BYTES
        samples = [
            "",
            "   ",
            "plain",
            "trailing   ",
            "crlf\r",
            "héllo wörld ✓",
            "x" * limit,
            "x" * (limit + 40),
            "tab\tseparated",
        ]
        content = "\n".join(samples) + "\n"
        hashes = self.hash_mod._line_hashes_pure(content)
        self.assertEqual(
            hashes,
            [
                "qeery",  # empty line
                "gwama",  # whitespace only
                "eqrus",  # plain
                "mayew",  # trailing spaces (canonicalized away)
                "ettab",  # bare CR
                "piwas",  # non-ASCII
                "vestx",  # exactly 500 bytes
                "lvzem",  # 540 bytes: same 500-byte hash source, different anchor
                "awaey",  # tab inside the line
            ],
        )


class RowFormattingTest(ExtensionTestCase):
    def test_fmt_row_joins_anchor_and_line_with_the_separator(self):
        resolve = self.ext.hashline.resolve
        self.assertEqual(resolve.fmt_row("abcde", "hello"), "abcde│hello")
        self.assertEqual(resolve.fmt_region(["abcde", "fghij"], ["one", "two"]), "abcde│one\nfghij│two")

    def test_fmt_region_rejects_mismatched_lengths(self):
        with self.assertRaises(ValueError):
            self.ext.hashline.resolve.fmt_region(["abcde"], ["one", "two"])

    def test_strip_row_prefix_kinds(self):
        strip = self.ext.hashline.hash.strip_row_prefix
        bare = strip("abcde│hello")
        self.assertEqual((bare.kind, bare.hash, bare.text), ("bare", "abcde", "hello"))
        plus = strip("+abcde│hello")
        self.assertEqual((plus.kind, plus.text), ("plus", "hello"))
        minus = strip("-abcde│hello")
        self.assertEqual((minus.kind, minus.text), ("minus", "hello"))
        plain = strip("hello")
        self.assertEqual((plain.kind, plain.hash, plain.text), (None, None, "hello"))


class ParseRefTest(ExtensionTestCase):
    def test_parses_a_bare_anchor(self):
        parse = self.ext.hashline.parse
        self.assertEqual(parse.parse_hash_ref("abcde"), {"hash": "abcde"})

    def test_lowercases_uppercase_anchors_with_a_warning(self):
        warnings = []
        result = self.ext.hashline.parse.parse_hash_ref("ABCDe", warnings)
        self.assertEqual(result, {"hash": "abcde"})
        self.assertTrue(any("W_ANCHOR_CASE" in warning for warning in warnings))

    def test_unwraps_quotes(self):
        self.assertEqual(self.ext.hashline.parse.parse_hash_ref('"abcde"'), {"hash": "abcde"})

    def test_rejects_a_full_served_row(self):
        with self.assertRaises(ValueError) as caught:
            self.ext.hashline.parse.parse_hash_ref("abcde│hello world")
        message = str(caught.exception)
        self.assertIn("E_BAD_REF", message)
        self.assertIn("5-character anchor", message)

    def test_rejects_a_json_array_envelope_of_many_lines(self):
        with self.assertRaises(ValueError):
            self.ext.hashline.parse.parse_hash_ref('["abcde│one", "fghij│two"].')


class ApplyEditTest(ExtensionTestCase):
    def setUp(self):
        super().setUp()
        self.apply = self.ext.hashline.apply
        self.hash_mod = self.ext.hashline.hash

    def hashes_for(self, content):
        return self.hash_mod._line_hashes_pure(content)

    def test_replaces_a_single_line(self):
        content = "alpha\nbeta\ngamma\n"
        hashes = self.hashes_for(content)
        result = self.apply.apply_edit(
            content,
            {
                "hash_bounds": ({"hash": hashes[1]}, {"hash": hashes[1]}),
                "content_lines": ["BETA"],
            },
            precomputed_hashes=hashes,
        )
        self.assertEqual(result["content"], "alpha\nBETA\ngamma\n")
        self.assertEqual((result["firstChangedLine"], result["lastChangedLine"]), (2, 2))

    def test_replaces_a_range_and_reports_the_span(self):
        content = "one\ntwo\nthree\nfour\n"
        hashes = self.hashes_for(content)
        result = self.apply.apply_edit(
            content,
            {
                "hash_bounds": ({"hash": hashes[1]}, {"hash": hashes[2]}),
                "content_lines": ["single line replaces two"],
            },
            precomputed_hashes=hashes,
        )
        self.assertEqual(result["content"], "one\nsingle line replaces two\nfour\n")
        self.assertEqual((result["firstChangedLine"], result["lastChangedLine"]), (2, 2))

    def test_noop_when_the_replacement_equals_the_original(self):
        content = "alpha\nbeta\n"
        hashes = self.hashes_for(content)
        result = self.apply.apply_edit(
            content,
            {
                "hash_bounds": ({"hash": hashes[0]}, {"hash": hashes[0]}),
                "content_lines": ["alpha"],
            },
            precomputed_hashes=hashes,
        )
        self.assertEqual(result["content"], content)
        self.assertIsNone(result["firstChangedLine"])
        self.assertEqual(result["noopEdit"]["loc"], hashes[0])

    def test_stale_anchor_is_rejected_with_feedback(self):
        content = "alpha\nbeta\n"
        stale = self.hashes_for("alpha\nbeta\ngamma\n")[2]
        hashes = self.hashes_for(content)
        with self.assertRaises(self.ext.hashline.resolve.AnchorMismatchError) as caught:
            self.apply.apply_edit(
                content,
                {
                    "hash_bounds": ({"hash": stale}, {"hash": stale}),
                    "content_lines": ["nope"],
                },
                precomputed_hashes=hashes,
            )
        self.assertIn(stale, str(caught.exception))

    def test_requires_precomputed_hashes(self):
        with self.assertRaises(ValueError) as caught:
            self.apply.apply_edit("alpha\n", {"hash_bounds": [], "content_lines": []})
        self.assertIn("allocated anchors", str(caught.exception))

    def test_separators_decide_the_eof_newline(self):
        """apply_edit joins replacement lines with LF; content_separators only decides
        whether a file that ends without a newline keeps one."""
        content = "one\ntwo"
        hashes = self.hashes_for(content)
        bounds = ({"hash": hashes[1]}, {"hash": hashes[1]})
        plain = self.apply.apply_edit(
            content, {"hash_bounds": bounds, "content_lines": ["TWO"]}, precomputed_hashes=hashes
        )
        self.assertEqual(plain["content"], "one\nTWO")
        with_separator = self.apply.apply_edit(
            content,
            {"hash_bounds": bounds, "content_lines": ["TWO"], "content_separators": ["\n"]},
            precomputed_hashes=hashes,
        )
        self.assertEqual(with_separator["content"], "one\nTWO\n")

    def test_plain_replacement_text_uses_lf(self):
        """Without separators the new line ends with LF; the tool layer maps the
        file's own endings back on top of the result."""
        content = "one\r\ntwo\r\n"
        hashes = self.hashes_for(content)
        result = self.apply.apply_edit(
            content,
            {
                "hash_bounds": ({"hash": hashes[1]}, {"hash": hashes[1]}),
                "content_lines": ["TWO"],
            },
            precomputed_hashes=hashes,
        )
        self.assertEqual(result["content"], "one\r\nTWO\n")
    def test_deleting_the_last_line_without_a_trailing_newline(self):
        content = "one\ntwo"
        hashes = self.hashes_for(content)
        result = self.apply.apply_edit(
            content,
            {
                "hash_bounds": ({"hash": hashes[1]}, {"hash": hashes[1]}),
                "content_lines": [],
            },
            precomputed_hashes=hashes,
        )
        self.assertEqual(result["content"], "one")

    def test_changed_range_ignores_identical_content(self):
        self.assertIsNone(self.apply.changed_range("a\nb\n", "a\nb\n"))
        self.assertEqual(
            self.apply.changed_range("a\nb\nc\n", "a\nB\nc\n"),
            {"firstChangedLine": 2, "lastChangedLine": 2},
        )


class MatchIsolationTest(ExtensionTestCase):
    """replace_match refuses a match whose edge touches an identifier character."""

    def setUp(self):
        super().setUp()
        self.isolation = self.ext.match_isolation

    def scan(self, lines, match_text, first_line=1):
        anchors = ["aaaaa", "bbbba", "cccca", "dddga", "eeeia"][: len(lines)]
        return self.isolation.scan_match_range(lines, anchors, match_text, first_line)

    def test_standalone_word_is_isolated(self):
        scan = self.scan(["call foo() now", "and foo again"], "foo")
        self.assertEqual(scan["occurrences"], 2)
        self.assertEqual(scan["violations"], [])

    def test_match_glued_to_a_letter_on_the_left_is_refused(self):
        scan = self.scan(["myVar name"], "Var")
        self.assertEqual(scan["occurrences"], 1)
        violation = scan["violations"][0]
        self.assertEqual(violation["side"], "before")
        self.assertEqual(violation["identifier"], "myVar")
        self.assertEqual(violation["column"], 3)
    def test_match_glued_on_the_right_is_refused(self):
        scan = self.scan(["fooBar = 1"], "foo")
        self.assertEqual(scan["violations"][0]["side"], "after")
        self.assertEqual(scan["violations"][0]["identifier"], "fooBar")

    def test_match_glued_on_both_sides(self):
        scan = self.scan(["xfooBarx = 1"], "fooBar")
        self.assertEqual(scan["violations"][0]["side"], "both")

    def test_underscore_and_dollar_count_as_identifier_characters(self):
        self.assertEqual(self.scan(["get_foo_value"], "foo")["violations"][0]["side"], "both")
        self.assertEqual(self.scan(["$foo$"], "foo")["violations"][0]["side"], "both")

    def test_punctuation_and_spaces_do_not_count(self):
        self.assertEqual(self.scan(["(foo)", "[foo]", " foo ", "foo."], "foo")["violations"], [])

    def test_cjk_characters_count_as_prose(self):
        scan = self.scan(["函数foo调用"], "foo")
        self.assertEqual(scan["occurrences"], 1)
        self.assertEqual(scan["violations"], [])

    def test_digit_adjacency_is_refused(self):
        self.assertEqual(len(self.scan(["foo2 = 1"], "foo")["violations"]), 1)

    def test_empty_match_text_is_ignored(self):
        scan = self.scan(["anything"], "")
        self.assertEqual(scan, {"occurrences": 0, "violations": []})

    def test_violations_carry_the_anchor_and_line_text(self):
        scan = self.scan(["prefix_foo suffix"], "foo", first_line=7)
        violation = scan["violations"][0]
        self.assertEqual(violation["anchor"], "aaaaa")
        self.assertEqual(violation["line"], 7)
        self.assertEqual(violation["lineText"], "prefix_foo suffix")

if __name__ == "__main__":
    unittest.main()