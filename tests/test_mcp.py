"""MCP plumbing that does not need a server: framing, naming, output limits, config."""

import json
import os
import shutil
import tempfile
import unittest

from tau.mcp import naming, output_limit
from tau.coding_agent import mcp_integration
from tau.mcp.jsonrpc import (
    McpError,
    dumps_message,
    is_json_rpc_notification,
    is_json_rpc_request,
    is_json_rpc_response,
    normalize_own_request_id,
    parse_json_rpc_message,
)


class JsonRpcTest(unittest.TestCase):
    def test_request_notification_and_response_shapes(self):
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        response = {"jsonrpc": "2.0", "id": 1, "result": {"tools": []}}
        error = {"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "nope"}}
        self.assertTrue(is_json_rpc_request(request))
        self.assertFalse(is_json_rpc_request(notification))
        self.assertTrue(is_json_rpc_notification(notification))
        self.assertFalse(is_json_rpc_notification(request))
        self.assertTrue(is_json_rpc_response(response))
        self.assertTrue(is_json_rpc_response(error))

    def test_a_response_needs_a_well_formed_error(self):
        self.assertFalse(is_json_rpc_response({"jsonrpc": "2.0", "id": 1, "error": {"code": "x", "message": "y"}}))
        self.assertFalse(is_json_rpc_response({"jsonrpc": "2.0", "id": 1, "error": "plain string"}))
        self.assertFalse(is_json_rpc_response({"jsonrpc": "2.0", "id": True, "result": {}}))

    def test_string_ids_are_normalized_to_integers(self):
        self.assertEqual(normalize_own_request_id("7"), 7)
        self.assertEqual(normalize_own_request_id(7), 7)
        self.assertEqual(normalize_own_request_id("abc"), "abc")
        self.assertEqual(normalize_own_request_id("01"), "01", "a leading zero is not an integer id")

    def test_parse_rejects_garbage(self):
        with self.assertRaises(McpError):
            parse_json_rpc_message({"hello": "world"})
        self.assertEqual(parse_json_rpc_message({"jsonrpc": "2.0", "id": 1, "method": "ping"})["method"], "ping")

    def test_messages_serialize_compactly_and_keep_unicode(self):
        line = dumps_message({"jsonrpc": "2.0", "id": 1, "result": {"text": "héllo"}})
        self.assertNotIn(" ", line)
        self.assertIn("héllo", line)


class NamingTest(unittest.TestCase):
    def test_tool_names_follow_the_convention(self):
        self.assertEqual(naming.create_mcp_tool_name("blender", "cube"), "mcp__blender__cube")

    def test_invalid_characters_become_underscores(self):
        self.assertEqual(naming.create_mcp_tool_name("my.server", "do thing"), "mcp__my_server__do_thing")

    def test_long_names_are_hashed_down_to_the_limit(self):
        name = naming.create_mcp_tool_name("server", "t" * 200)
        self.assertLessEqual(len(name), naming.MAX_TOOL_NAME_LENGTH)
        self.assertTrue(name.endswith("_" + name.split("_")[-1]))

    def test_hashing_is_stable_and_distinguishes_servers(self):
        first = naming.create_mcp_tool_name("a", "x" * 200)
        self.assertEqual(first, naming.create_mcp_tool_name("a", "x" * 200))
        self.assertNotEqual(first, naming.create_mcp_tool_name("b", "x" * 200))

    def test_a_taken_name_is_hashed_too(self):
        hashed = naming.create_mcp_tool_name("s", "tool", is_taken=lambda candidate: True)
        self.assertNotEqual(hashed, "mcp__s__tool")

    def test_namespace_replaces_dashes(self):
        self.assertEqual(naming.mcp_namespace("my-server"), "mcp__my_server")

    def test_server_summary_prefers_the_first_content_line(self):
        self.assertEqual(naming.mcp_server_summary("Blender bridge.\nMore.", None), "Blender bridge.")
        self.assertEqual(naming.mcp_server_summary(None, "Instructions:\nDoes things."), "Does things.")
        self.assertEqual(naming.mcp_server_summary("", ""), "")


class OutputLimitTest(unittest.TestCase):
    def test_short_content_is_untouched(self):
        content = [{"type": "text", "text": "small"}]
        result = output_limit.limit_mcp_content(content)
        self.assertIs(result["content"], content)
        self.assertNotIn("fullOutputPath", result)

    def test_long_text_is_truncated_and_reports_the_path(self):
        content = [{"type": "text", "text": "x" * (output_limit.MCP_OUTPUT_MAX_BYTES + 500)}]
        saved = []

        def save(data, extension):
            saved.append((len(data), extension))
            return "/tmp/full.txt"

        result = output_limit.limit_mcp_content(content, save)
        text = result["content"][0]["text"]
        self.assertIn("Warning: truncated output", text)
        self.assertIn("/tmp/full.txt", text)
        self.assertEqual(result["fullOutputPath"], "/tmp/full.txt")
        self.assertEqual(saved[0][1], ".txt")

    def test_images_survive_truncation(self):
        content = [
            {"type": "text", "text": "y" * (output_limit.MCP_OUTPUT_MAX_BYTES + 10)},
            {"type": "image", "data": "abc", "mimeType": "image/png"},
        ]
        result = output_limit.limit_mcp_content(content)
        kinds = [block["type"] for block in result["content"]]
        self.assertEqual(kinds, ["text", "image"])

    def test_a_failing_saver_is_reported_in_the_text(self):
        content = [{"type": "text", "text": "z" * (output_limit.MCP_OUTPUT_MAX_BYTES + 10)}]

        def save(data, extension):
            raise OSError("disk full")

        result = output_limit.limit_mcp_content(content, save)
        self.assertIn("Could not save the full output", result["content"][0]["text"])


def _server_names(agent_dir, cwd, trusted):
    return sorted(entry.name for entry in mcp_integration.load_mcp_config(agent_dir, cwd, trusted).servers)


class McpConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tau-mcp-cfg-")
        self.agent_dir = os.path.join(self.tmp, "agent")
        os.makedirs(self.agent_dir)
        self.cwd = os.path.join(self.tmp, "project")
        os.makedirs(self.cwd)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_reads_the_global_config(self):
        with open(os.path.join(self.agent_dir, "mcp.json"), "w") as handle:
            json.dump({"mcpServers": {"demo": {"command": "node", "args": ["server.js"]}}}, handle)
        loaded = mcp_integration.load_mcp_config(self.agent_dir, self.cwd, False)
        self.assertEqual([entry.name for entry in loaded.servers], ["demo"])
        self.assertEqual(loaded.servers[0].config["command"], "node")

    def test_a_trusted_project_can_override(self):
        os.makedirs(os.path.join(self.cwd, ".tau"), exist_ok=True)
        with open(os.path.join(self.agent_dir, "mcp.json"), "w") as handle:
            json.dump({"mcpServers": {"a": {"command": "a"}}}, handle)
        with open(os.path.join(self.cwd, ".tau", "mcp.json"), "w") as handle:
            json.dump({"mcpServers": {"b": {"command": "b"}}}, handle)
        servers = _server_names(self.agent_dir, self.cwd, True)
        self.assertEqual(sorted(servers), ["a", "b"])

    def test_an_untrusted_project_ignores_its_config(self):
        os.makedirs(os.path.join(self.cwd, ".tau"), exist_ok=True)
        with open(os.path.join(self.agent_dir, "mcp.json"), "w") as handle:
            json.dump({"mcpServers": {"a": {"command": "a"}}}, handle)
        with open(os.path.join(self.cwd, ".tau", "mcp.json"), "w") as handle:
            json.dump({"mcpServers": {"b": {"command": "b"}}}, handle)
        self.assertEqual(_server_names(self.agent_dir, self.cwd, False), ["a"])

    def test_a_broken_config_file_is_ignored(self):
        with open(os.path.join(self.agent_dir, "mcp.json"), "w") as handle:
            handle.write("{not json")
        self.assertEqual(_server_names(self.agent_dir, self.cwd, False), [])


if __name__ == "__main__":
    unittest.main()