"""--no-context-files: empty the system context (context files + APPEND_SYSTEM.md)."""

import os
import shutil
import tempfile
import unittest

from tau.agent_core.agent import Agent
from tau.coding_agent.agent_session import AgentSession
from tau.coding_agent.session_manager import SessionManager
from tau.coding_agent.system_prompt import build_system_prompt_sections


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


class NoContextFilesTest(unittest.TestCase):
    def setUp(self):
        self.cwd = tempfile.mkdtemp()
        self.agent_dir = tempfile.mkdtemp()
        write(os.path.join(self.cwd, "AGENTS.md"), "PROJECT RULES")
        write(os.path.join(self.cwd, ".tau", "APPEND_SYSTEM.md"), "PROJECT APPEND")
        write(os.path.join(self.agent_dir, "APPEND_SYSTEM.md"), "GLOBAL APPEND")

    def tearDown(self):
        shutil.rmtree(self.cwd, ignore_errors=True)
        shutil.rmtree(self.agent_dir, ignore_errors=True)

    def make_session(self, no_context_files, append_system_prompt=None):
        agent = Agent(
            stream_fn=None,
            initial_state={
                "systemPrompt": "",
                "model": None,
                "thinkingLevel": "off",
                "tools": [],
                "messages": [],
            },
            convert_to_llm=None,
            session_id="test",
        )
        session = AgentSession(
            agent=agent,
            session_manager=SessionManager.in_memory(self.cwd),
            settings_manager=None,
            cwd=self.cwd,
            model_runtime=None,
            agent_dir=self.agent_dir,
            append_system_prompt=append_system_prompt,
            no_context_files=no_context_files,
        )
        session._rebuild_system_prompt([])
        return session

    def test_default_loads_context_files_and_append_system(self):
        session = self.make_session(no_context_files=False)
        paths = [cf["path"] for cf in session._context_files]
        self.assertIn(os.path.join(self.cwd, "AGENTS.md"), paths)
        self.assertIn("PROJECT APPEND", session._append_system_prompt)
        self.assertIn("GLOBAL APPEND", session._append_system_prompt)
        sections = build_system_prompt_sections(session._base_system_prompt_options)
        self.assertIn("project_context", sections)
        self.assertIn("addendum", sections)

    def test_flag_skips_context_files_and_append_system_files(self):
        session = self.make_session(no_context_files=True)
        self.assertEqual(session._context_files, [])
        self.assertNotIn("PROJECT APPEND", session._append_system_prompt)
        self.assertNotIn("GLOBAL APPEND", session._append_system_prompt)
        sections = build_system_prompt_sections(session._base_system_prompt_options)
        self.assertNotIn("project_context", sections)
        self.assertNotIn("addendum", sections)

    def test_flag_keeps_explicit_append_system_prompt_values(self):
        session = self.make_session(no_context_files=True, append_system_prompt=["EXPLICIT TEXT"])
        self.assertNotIn("PROJECT APPEND", session._append_system_prompt)
        self.assertIn("EXPLICIT TEXT", session._append_system_prompt)
        sections = build_system_prompt_sections(session._base_system_prompt_options)
        self.assertIn("EXPLICIT TEXT", sections.get("addendum", ""))


if __name__ == "__main__":
    unittest.main()