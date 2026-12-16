"""Write-hook hash echo, model gating, and the auto-read notice."""

import unittest

from .helpers import ExtensionTestCase


class WriteHookTest(ExtensionTestCase):
    def setUp(self):
        super().setUp()
        self.read = self.tool("read")["execute"]

    def served_anchors(self, name="a.txt"):
        text = self.text_of(self.read("t1", {"path": name}, ctx=self.ctx()))
        return [line.split("│", 1)[0] for line in text.split("\n") if "│" in line]

    def test_a_plain_write_is_allowed(self):
        denial = self.ext.write_hook.served_hash_echo_denial("a.txt", "alpha\nbeta\n", self.cwd)
        self.assertIsNone(denial)

    def test_writing_a_served_anchor_row_back_is_refused(self):
        self.write_file("a.txt", "alpha\nbeta\n")
        anchors = self.served_anchors()
        content = f"{anchors[0]}│alpha\n{anchors[1]}│beta\n"
        denial = self.ext.write_hook.served_hash_echo_denial("a.txt", content, self.cwd)
        self.assertIsNotNone(denial)
        self.assertIn("E_WRITE_HASH_ECHO", denial)
        # The first echoed row is the one reported.
        self.assertIn(anchors[0], denial)
        self.assertIn("line 1", denial)

    def test_an_anchor_for_another_file_is_not_an_echo(self):
        self.write_file("a.txt", "alpha\n")
        self.write_file("b.txt", "beta\n")
        other = self.text_of(self.read("t2", {"path": "b.txt"}, ctx=self.ctx())).split("│")[0]
        denial = self.ext.write_hook.served_hash_echo_denial("a.txt", f"{other}│beta\n", self.cwd)
        self.assertIsNone(denial)

    def test_a_numbered_gutter_prefix_still_counts(self):
        self.write_file("a.txt", "alpha\nbeta\n")
        anchors = self.served_anchors()
        denial = self.ext.write_hook.served_hash_echo_denial(
            "a.txt", f" 2 │ {anchors[1]}│beta\n", self.cwd
        )
        self.assertIsNotNone(denial)

    def test_similarity_to_an_anchor_is_not_an_echo(self):
        self.write_file("a.txt", "alpha\n")
        self.served_anchors()
        denial = self.ext.write_hook.served_hash_echo_denial("a.txt", "zzzzz│not served\n", self.cwd)
        self.assertIsNone(denial)


class ModelGateTest(unittest.TestCase):
    def setUp(self):
        self.gate = _load().model_gate

    def test_no_globs_never_disables(self):
        model = {"id": "m", "provider": "p", "api": "openai"}
        self.assertFalse(self.gate.model_disabled(model, []))
        self.assertFalse(self.gate.model_disabled(None, ["*"]))

    def test_bare_id_provider_path_and_api_labels(self):
        model = {"id": "llama", "provider": "local", "api": "openai-completions"}
        self.assertTrue(self.gate.model_disabled(model, ["llama"]))
        self.assertTrue(self.gate.model_disabled(model, ["local/llama"]))
        self.assertTrue(self.gate.model_disabled(model, ["openai-completions"]))
        self.assertFalse(self.gate.model_disabled(model, ["other"]))

    def test_globs_support_wildcards_and_question_marks(self):
        model = {"id": "qwen-35b", "provider": "local"}
        self.assertTrue(self.gate.model_disabled(model, ["qwen-*"]))
        self.assertTrue(self.gate.model_disabled(model, ["qwen-3?b"]))
        self.assertFalse(self.gate.model_disabled(model, ["claude-*"]))

    def test_matching_is_case_insensitive(self):
        model = {"id": "MiXeD", "provider": "P"}
        self.assertTrue(self.gate.model_disabled(model, ["mixed"]))

    def test_regex_characters_in_a_glob_are_literal(self):
        model = {"id": "a.b", "provider": "p"}
        self.assertTrue(self.gate.model_disabled(model, ["a.b"]))
        self.assertFalse(self.gate.model_disabled(model, ["a.c"]))
        self.assertFalse(self.gate.model_disabled(model, ["a"]))

    def test_the_anchor_tool_list_matches_the_registered_tools(self):
        registered = set()

        class RecordingAPI:
            name = "test"

            def on(self, event, handler):
                return lambda: None

            def register_tool(self, tool):
                registered.add(tool["name"])

            def register_command(self, name, options):
                pass

            def get_active_tools(self):
                return sorted(registered)

            def set_active_tools(self, names):
                pass

            def notify(self, message, level="info"):
                pass

            def get_flag(self, name):
                return None

        _load().activate(RecordingAPI())
        self.assertEqual(set(self.gate.ANCHOR_TOOL_NAMES), registered)


class AutoReadTest(ExtensionTestCase):
    def setUp(self):
        super().setUp()
        self.auto_read = _load().auto_read_all

    def test_auto_read_all_is_off_by_default(self):
        self.assertEqual(self.ext.config.read_config()["autoReadAll"], "off")

    def test_off_mode_injects_nothing(self):
        self.write_file("a.txt", "alpha\n")
        self.assertIsNone(self.auto_read.build_auto_read_all_injection(self.cwd, 10_000, "off"))

    def test_full_mode_lists_the_files_with_anchors(self):
        self.write_file("a.txt", "alpha\nbeta\n")
        injection = self.auto_read.build_auto_read_all_injection(self.cwd, 10_000, "full", require_git=False)
        self.assertEqual(injection["files"], 1)
        self.assertEqual(injection["completeFiles"], 1)
        self.assertIn("=== a.txt ===", injection["text"])
        self.assertRegex(injection["text"], r"(?m)^[a-z]{5}│alpha$")

    def test_an_empty_directory_injects_nothing(self):
        self.assertIsNone(self.auto_read.build_auto_read_all_injection(self.cwd, 10_000, "full", require_git=False))


def _load():
    from .helpers import load_extension

    return load_extension()


if __name__ == "__main__":
    unittest.main()