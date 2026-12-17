"""Tool-disabling flags: an explicit empty tool set must stay empty in the prompt."""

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


class EmptyToolSetTest(unittest.TestCase):
    def test_an_explicit_empty_selected_tools_stays_empty(self):
        sections = build_system_prompt_sections({
            "cwd": "/tmp",
            "selectedTools": [],
            "toolSnippets": {"read": ("Read file contents",), "bash": ("Execute bash commands",)},
        })
        self.assertIn("(none)", sections["tools"])
        self.assertNotIn("read:", sections["tools"])
        self.assertNotIn("Additional tools", sections["tools"])
        self.assertNotIn("Use bash", sections["rules"])
        self.assertNotIn("Use read", sections["rules"])

    def test_a_missing_selected_tools_still_defaults_to_the_builtins(self):
        sections = build_system_prompt_sections({
            "cwd": "/tmp",
            "toolSnippets": {"read": ("Read file contents",)},
        })
        self.assertIn("read:", sections["tools"])
        self.assertIn("Additional tools", sections["tools"])


class NoBuiltinToolsFlagTest(unittest.TestCase):
    def test_the_flag_parses(self):
        self.assertTrue(parse_args(["-nbt"]).no_builtin_tools)
        self.assertTrue(parse_args(["--no-builtin-tools"]).no_builtin_tools)

    def test_no_builtin_tools_leaves_the_active_set_empty(self):
        cwd = tempfile.mkdtemp()
        try:
            session = create_agent_session(
                cwd=cwd,
                session_manager=SessionManager.in_memory(cwd),
                settings_manager=_StubSettings(),
                model_runtime=None,
                no_skills=True,
                no_mcp=True,
                no_builtin_tools=True,
            )
            self.assertEqual(session.get_active_tool_names(), [])
            # Built-in tools are still registered, just not active by default.
            self.assertIn("read", session.get_tool_names())
        finally:
            shutil.rmtree(cwd, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()