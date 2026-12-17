"""--no-extensions / -ne: the flag must reach the session's extension loading."""

import shutil
import tempfile
import unittest

from tau.coding_agent.agent_session import create_agent_session
from tau.coding_agent.args import parse_args
from tau.coding_agent.session_manager import SessionManager

class _StubSettings:
    def get(self, key, default=None):
        return default


class NoExtensionsFlagTest(unittest.TestCase):
    def test_the_flags_set_the_args_field(self):
        self.assertTrue(parse_args(["-ne"]).no_extensions)
        self.assertTrue(parse_args(["--no-extensions"]).no_extensions)
        self.assertFalse(parse_args([]).no_extensions)

    def test_load_extensions_false_builds_no_extension_host(self):
        cwd = tempfile.mkdtemp()
        try:
            session = create_agent_session(
                cwd=cwd,
                session_manager=SessionManager.in_memory(cwd),
                settings_manager=_StubSettings(),
                model_runtime=None,
                no_skills=True,
                no_mcp=True,
                load_extensions=False,
            )
            self.assertIsNone(session.extension_host)
            self.assertFalse(session.load_extensions)
            # Built-in tools are unaffected by the extension gate.
            for name in ("read", "bash", "edit", "write"):
                self.assertIn(name, session.get_tool_names())
        finally:
            shutil.rmtree(cwd, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()