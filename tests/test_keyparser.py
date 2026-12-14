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
        hover = one("\x1b[<35;3;4M")
        self.assertEqual(hover[0], "mouse_motion")
        self.assertEqual(hover[1]["button"], 3)
        drag = one("\x1b[<32;10;20M")
        self.assertEqual(drag[0], "mouse_motion")
        self.assertEqual(drag[1]["button"], 0)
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


class KittyKeyboardProtocolTest(unittest.TestCase):
    """CSI u decoding, for terminals that report modifiers (kitty with the protocol)."""

    def key(self, sequence):
        parser = KeyParser()
        parser.feed(sequence)
        return parser.next_key()

    def test_shift_and_alt_enter(self):
        self.assertEqual(self.key("\x1b[13;2u"), ("shift+enter", {}))
        self.assertEqual(self.key("\x1b[13;3u"), ("alt+enter", {}))
        self.assertEqual(self.key("\x1b[13u"), ("enter", {}))

    def test_control_letters(self):
        self.assertEqual(self.key("\x1b[99;5u"), ("ctrl+c", {}))
        self.assertEqual(self.key("\x1b[100;5u"), ("ctrl+d", {}))
        self.assertEqual(self.key("\x1b[97;5u"), ("ctrl+a", {}))

    def test_other_modified_keys(self):
        self.assertEqual(self.key("\x1b[9;2u"), ("shift+tab", {}))
        self.assertEqual(self.key("\x1b[111;3u"), ("alt+o", {}))
        self.assertEqual(self.key("\x1b[27u"), ("escape", {}))
        self.assertEqual(self.key("\x1b[127u"), ("backspace", {}))

    def test_plain_codepoints_are_characters(self):
        self.assertEqual(self.key("\x1b[97u"), ("char", {"char": "a"}))
        self.assertEqual(self.key("\x1b[955u"), ("char", {"char": "λ"}))

    def test_caps_and_num_lock_bits_are_ignored(self):
        # The wire value is (mask + 1); caps lock is bit 64, num lock bit 128.
        self.assertEqual(self.key("\x1b[13;65u"), ("enter", {}))
        self.assertEqual(self.key("\x1b[13;129u"), ("enter", {}))
        self.assertEqual(self.key("\x1b[13;66u"), ("shift+enter", {}), "caps lock plus shift")

    def test_key_release_and_repeat_are_ignored(self):
        self.assertEqual(self.key("\x1b[97;1:3u"), ("ignore", {}))
        self.assertEqual(self.key("\x1b[97;1:2u"), ("ignore", {}))
        self.assertEqual(self.key("\x1b[97;1:1u"), ("char", {"char": "a"}))

    def test_alternate_keys_do_not_change_the_character(self):
        self.assertEqual(self.key("\x1b[97:65;2u"), ("char", {"char": "a"}))

    def test_functional_keys_in_the_private_use_area(self):
        self.assertEqual(self.key("\x1b[57423u"), ("home", {"modifiers": 0}))
        self.assertEqual(self.key("\x1b[57424u"), ("end", {"modifiers": 0}))
        self.assertEqual(self.key("\x1b[57421u"), ("pageup", {"modifiers": 0}))
        self.assertEqual(self.key("\x1b[57426u"), ("delete", {"modifiers": 0}))
        self.assertEqual(self.key("\x1b[57419;5u"), ("up", {"modifiers": 4}))
        self.assertEqual(self.key("\x1b[57400u"), ("char", {"char": "1"}))

    def test_protocol_requests_and_replies_are_consumed(self):
        # The request and the terminal's flag report must not type anything.
        self.assertEqual(self.key("\x1b[>1u")[0], "unknown")
        self.assertEqual(self.key("\x1b[?1u")[0], "unknown")
        parsed = keys_for("\x1b[>1u\x1b[?1uhello")
        self.assertEqual([info.get("char") for key, info in parsed if key == "char"], list("hello"))

    def test_the_legacy_shift_enter_sequence_still_works(self):
        self.assertEqual(self.key("\x1b[27;2;13~"), ("shift+enter", {}))

    def test_request_and_pop_sequences(self):
        from tau.tui.app import KITTY_KEYBOARD_POP, KITTY_KEYBOARD_REQUEST

        self.assertEqual(KITTY_KEYBOARD_REQUEST, "\x1b[>1u")
        self.assertTrue(KITTY_KEYBOARD_POP.startswith("\x1b["))

class StringSequenceTest(unittest.TestCase):
    """Terminal string replies (APC/OSC/DCS) are consumed whole, never typed.

    Kitty answers a rejected graphics command with an APC reply; leaking its
    payload types "Gi=1;EINVAL:..." into the editor, which then gets submitted
    as a user message.
    """

    def test_kitty_graphics_error_reply_bel_terminated(self):
        parsed = keys_for("\x1b_Gi=1;EINVAL:Zero width/height not allowed\x07ok")
        self.assertEqual([info.get("char") for key, info in parsed if key == "char"], list("ok"))

    def test_kitty_graphics_error_reply_st_terminated(self):
        parsed = keys_for("\x1b_Gi=1;EINVAL:Zero width/height not allowed\x1b\\ok")
        self.assertEqual([info.get("char") for key, info in parsed if key == "char"], list("ok"))

    def test_st_split_across_reads_waits(self):
        parser = KeyParser()
        parser.feed("\x1b_Gi=1;x")
        self.assertIsNone(parser.next_key())
        self.assertEqual(parser.buffer, "\x1b_Gi=1;x")
        parser.feed("\x1b\\ok")
        events = []
        while True:
            event = parser.next_key()
            if event is None:
                break
            events.append(event)
        self.assertEqual([info.get("char") for key, info in events if key == "char"], list("ok"))

    def test_osc_title_reply_is_consumed(self):
        parsed = keys_for("\x1b]0;tau - project\x07ok")
        self.assertEqual([info.get("char") for key, info in parsed if key == "char"], list("ok"))

    def test_alt_combinations_still_work(self):
        self.assertEqual(one("\x1ba"), ("alt+a", {}))
        self.assertEqual(one("\x1b\r"), ("alt+enter", {}))


if __name__ == "__main__":
    unittest.main()