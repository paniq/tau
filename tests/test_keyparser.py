"""The key decoder: escape sequences, control characters, and multibyte input.

A mis-parsed key means a keybinding silently does nothing, so the awkward cases
(describe-what-happened sequences, alt combinations, UTF-8) are worth pinning down.
"""

import unittest

from tau.tui.app import KeyParser


def keys_for(text):
    parser = KeyParser()
    parser.feed(text)
    out = []
    while True:
        event = parser.next_key()
        if event is None:
            break
        out.append(event)
    return out


def one(text):
    parsed = keys_for(text)
    assert len(parsed) == 1, f"expected one key from {text!r}, got {parsed}"
    return parsed[0]


class PrintableTest(unittest.TestCase):
    def test_plain_characters(self):
        self.assertEqual(keys_for("abc"), [("char", {"char": "a"}), ("char", {"char": "b"}), ("char", {"char": "c"})])

    def test_uppercase_and_punctuation(self):
        self.assertEqual(one("L"), ("char", {"char": "L"}))
        self.assertEqual(one("é"), ("char", {"char": "é"}))

    def test_multibyte_character_arrives_whole(self):
        self.assertEqual(one("✓"), ("char", {"char": "✓"}))
        self.assertEqual(one("🎧"), ("char", {"char": "🎧"}))

    def test_a_replacement_character_passes_through(self):
        """The TUI decodes bytes with errors="replace", so a broken sequence is U+FFFD."""
        self.assertEqual(one("\ufffd"), ("char", {"char": "\ufffd"}))


class ControlCharacterTest(unittest.TestCase):
    def test_named_control_keys(self):
        self.assertEqual(one("\r"), ("enter", {}))
        self.assertEqual(one("\n"), ("newline", {}))
        self.assertEqual(one("\t"), ("tab", {}))
        self.assertEqual(one("\x7f"), ("backspace", {}))
        self.assertEqual(one("\b"), ("backspace", {}))

    def test_ctrl_letters_become_ctrl_names(self):
        self.assertEqual(one("\x01"), ("ctrl+a", {}))
        self.assertEqual(one("\x0f"), ("ctrl+o", {}))
        self.assertEqual(one("\x18"), ("ctrl+x", {}))
        self.assertEqual(one("\x04"), ("ctrl+d", {}))


class EscapeTest(unittest.TestCase):
    def test_lone_escape_is_incomplete_until_more_arrives(self):
        parser = KeyParser()
        parser.feed("\x1b")
        self.assertIsNone(parser.next_key())
        parser.feed("[A")
        self.assertEqual(parser.next_key(), ("up", {"modifiers": 0}))

    def test_alt_combinations(self):
        self.assertEqual(one("\x1bo"), ("alt+o", {}))
        self.assertEqual(one("\x1b\x7f"), ("delete_word_left", {}))
        self.assertEqual(one("\x1b\r"), ("alt+enter", {}))

    def test_arrows_carry_their_modifiers(self):
        self.assertEqual(one("\x1b[A"), ("up", {"modifiers": 0}))
        self.assertEqual(one("\x1b[B"), ("down", {"modifiers": 0}))
        self.assertEqual(one("\x1b[1;5D"), ("left", {"modifiers": 4}))
        self.assertEqual(one("\x1b[1;3D"), ("left", {"modifiers": 2}))
        self.assertEqual(one("\x1b[1;2C"), ("right", {"modifiers": 1}))

    def test_home_end_and_paging(self):
        self.assertEqual(one("\x1b[H"), ("home", {"modifiers": 0}))
        self.assertEqual(one("\x1b[F"), ("end", {"modifiers": 0}))
        self.assertEqual(one("\x1b[5~"), ("pageup", {}))
        self.assertEqual(one("\x1b[6~"), ("pagedown", {}))
        self.assertEqual(one("\x1b[3~"), ("delete", {}))

    def test_ctrl_home_and_ctrl_end(self):
        self.assertEqual(one("\x1b[7^"), ("home", {"modifiers": 4}))
        self.assertEqual(one("\x1b[8^"), ("end", {"modifiers": 4}))

    def test_shift_tab(self):
        self.assertEqual(one("\x1b[Z"), ("shift+tab", {}))

    def test_mouse_sequences(self):
        press = one("\x1b[<0;10;20M")
        self.assertEqual(press[0], "mouse_press")
        self.assertEqual(press[1]["col"], 10)
        self.assertEqual(press[1]["row"], 20)
        release = one("\x1b[<0;10;20m")
        self.assertEqual(release[0], "mouse_release")
        motion = one("\x1b[<35;3;4M")
        self.assertEqual(motion[0], "mouse_motion")
        wheel = one("\x1b[<64;1;1M")
        self.assertEqual(wheel[0], "wheel_up")

    def test_an_incomplete_sequence_stays_buffered(self):
        parser = KeyParser()
        parser.feed("a\x1b[1;")
        self.assertEqual(parser.next_key(), ("char", {"char": "a"}))
        self.assertIsNone(parser.next_key())
        parser.feed("5D")
        self.assertEqual(parser.next_key(), ("left", {"modifiers": 4}))


class MixedStreamTest(unittest.TestCase):
    def test_a_typed_command_with_arrows_and_ctrl(self):
        stream = "/tree\r\x1b[B\x1b[B\x1b[1;5D"
        self.assertEqual(
            keys_for(stream),
            [
                ("char", {"char": "/"}),
                ("char", {"char": "t"}),
                ("char", {"char": "r"}),
                ("char", {"char": "e"}),
                ("char", {"char": "e"}),
                ("enter", {}),
                ("down", {"modifiers": 0}),
                ("down", {"modifiers": 0}),
                ("left", {"modifiers": 4}),
            ],
        )

    def test_utf8_command_line(self):
        parsed = keys_for("héllo ✓")
        self.assertEqual([key for key, _ in parsed], ["char"] * 7)
        self.assertEqual([info["char"] for _, info in parsed], ["h", "é", "l", "l", "o", " ", "✓"])


if __name__ == "__main__":
    unittest.main()