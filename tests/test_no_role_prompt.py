"""--no-role-prompt: omit the default coding-assistant preamble and docs sections."""

import shutil
import tempfile
import unittest

from tau.coding_agent.agent_session import create_agent_session
from tau.coding_agent.args import parse_args
from tau.coding_agent.session_manager import SessionManager
from tau.coding_agent.system_prompt import build_system_prompt_sections


class _StubSettings:
    def get(self, key, default=None):
        return default


SNIPPETS = {"read": ("Read file contents",)}


class NoRolePromptTest(unittest.TestCase):
    def test_the_flag_parses(self):
        self.assertTrue(parse_args(["--no-role-prompt"]).no_role_prompt)
        self.assertTrue(parse_args(["-nrp"]).no_role_prompt)
        self.assertFalse(parse_args([]).no_role_prompt)

    def test_the_flag_drops_preamble_docs_and_generic_rules(self):
        sections = build_system_prompt_sections({
            "cwd": "/tmp",
            "selectedTools": [],
            "noRolePrompt": True,
            "toolSnippets": SNIPPETS,
        })
        self.assertNotIn("preamble", sections)
        self.assertNotIn("docs", sections)
        self.assertNotIn("rules", sections)
        self.assertIn("tools", sections)

    def test_the_flag_keeps_tool_specific_rules(self):
        sections = build_system_prompt_sections({
            "cwd": "/tmp",
            "noRolePrompt": True,
            "toolSnippets": SNIPPETS,
            "toolGuidelines": {"read": ["Use read to examine files instead of cat or sed."]},
        })
        self.assertIn("Use read to examine files", sections["rules"])
        self.assertNotIn("Be concise", sections["rules"])
        self.assertNotIn("Show file paths", sections["rules"])

    def test_the_default_prompt_keeps_preamble_and_docs(self):
        sections = build_system_prompt_sections({"cwd": "/tmp", "toolSnippets": SNIPPETS})
        self.assertIn("preamble", sections)
        self.assertIn("coding assistant", sections["preamble"])
        self.assertIn("docs", sections)

    def test_an_explicit_custom_prompt_still_wins(self):
        sections = build_system_prompt_sections({
            "cwd": "/tmp",
            "customPrompt": "You are a pirate.",
            "noRolePrompt": True,
            "toolSnippets": SNIPPETS,
        })
        self.assertIn("You are a pirate.", sections["preamble"])
        self.assertNotIn("docs", sections)

    def test_a_session_built_with_the_flag_has_no_preamble(self):
        cwd = tempfile.mkdtemp()
        try:
            session = create_agent_session(
                cwd=cwd,
                session_manager=SessionManager.in_memory(cwd),
                settings_manager=_StubSettings(),
                model_runtime=None,
                no_skills=True,
                no_mcp=True,
                no_role_prompt=True,
            )
            sections = build_system_prompt_sections(session._base_system_prompt_options)
            self.assertNotIn("preamble", sections)
            self.assertNotIn("docs", sections)
        finally:
            shutil.rmtree(cwd, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()