"""The web front end: event fan-out, the state snapshot, and the HTTP surface.

Driven against a scripted model, so the whole path from a POST to an SSE frame is
covered without a network or a token.
"""

import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

from tau.ai.event_stream import AssistantMessageEventStream
from tau.ai.types import AssistantMessage, Model, TextContent, ToolCall
from tau.coding_agent.agent_session import create_agent_session
from tau.coding_agent.session_manager import SessionManager
from tau.web.hub import EventHub
from tau.web.server import WebApp, create_server
from tau.web.state import build_state


class _StubSettings:
    def get(self, key, default=None):
        return default


class _ScriptedModel:
    def __init__(self, *messages):
        self.messages = list(messages)

    def __call__(self, model, context, options):
        stream = AssistantMessageEventStream()
        message = self.messages.pop(0) if self.messages else _text_message("(nothing scripted)")
        stream.push({"type": "start", "partial": message})
        stream.push({"type": "done", "message": message})
        return stream


class _StubRuntime:
    def __init__(self, messages):
        self.model = Model(id="fake", name="Fake", api="openai-completions", provider="fake", base_url="http://x")
        self.script = _ScriptedModel(*messages)

    def get_model(self, provider, model_id):
        return self.model

    def get_available_snapshot(self):
        return [self.model]

    def stream_simple(self, model, context, options=None):
        return self.script(model, context, options or {})


def _text_message(text):
    return AssistantMessage(content=[TextContent(text=text)], provider="fake", model="fake", stop_reason="stop")


def _tool_message(call_id, name, arguments):
    return AssistantMessage(
        content=[ToolCall(id=call_id, name=name, arguments=arguments)],
        provider="fake",
        model="fake",
        stop_reason="toolUse",
    )


def make_session(cwd, messages, session_manager=None):
    runtime = _StubRuntime(messages)
    return create_agent_session(
        cwd=cwd,
        session_manager=session_manager or SessionManager.in_memory(cwd),
        settings_manager=_StubSettings(),
        model_runtime=runtime,
        model=runtime.model,
        thinking_level="off",
        tool_names=[],
        no_skills=True,
        no_mcp=True,
        load_extensions=False,
    )


class HubTest(unittest.TestCase):
    def test_a_subscriber_receives_what_is_published(self):
        hub = EventHub()
        subscriber = hub.subscribe()
        hub.publish({"type": "agent_start"})
        batch = subscriber.next_batch(timeout=1.0)
        self.assertEqual([item["data"]["type"] for item in batch], ["agent_start"])

    def test_a_late_subscriber_replays_the_ring(self):
        hub = EventHub()
        hub.publish({"type": "agent_start"})
        hub.publish({"type": "agent_end"})
        subscriber = hub.subscribe(last_event_id=1)
        batch = subscriber.next_batch(timeout=1.0)
        self.assertEqual([item["data"]["type"] for item in batch], ["agent_end"])

    def test_streaming_deltas_coalesce_to_the_latest(self):
        hub = EventHub()
        subscriber = hub.subscribe()
        for index in range(5):
            hub.publish({"type": "message_update", "message": {"content": [{"type": "text", "text": str(index)}]}})
        batch = subscriber.next_batch(timeout=1.0)
        updates = [item for item in batch if item["data"]["type"] == "message_update"]
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0]["data"]["message"]["content"][0]["text"], "4")

    def test_messages_become_plain_json(self):
        hub = EventHub()
        subscriber = hub.subscribe()
        hub.publish({"type": "message_end", "message": _text_message("hi")})
        payload = subscriber.next_batch(timeout=1.0)[0]["data"]
        self.assertEqual(payload["message"]["content"][0]["text"], "hi")
        json.dumps(payload)


class StateTest(unittest.TestCase):
    def setUp(self):
        self.cwd = tempfile.mkdtemp(prefix="tau-web-state-")
        self.session = make_session(self.cwd, [_text_message("hello")])

    def tearDown(self):
        shutil.rmtree(self.cwd, ignore_errors=True)

    def test_the_snapshot_describes_model_tools_and_context(self):
        snapshot = build_state(self.session, _StubRuntime([]))
        self.assertEqual(snapshot["model"]["label"], "fake/fake")
        self.assertEqual(snapshot["thinking"]["current"], "off")
        self.assertIn("read", snapshot["tools"]["available"])
        self.assertEqual(snapshot["messages"], [])
        self.assertFalse(snapshot["running"])

    def test_system_messages_stay_out_of_the_transcript(self):
        self.session.prompt("hi")
        snapshot = build_state(self.session)
        roles = [message["role"] for message in snapshot["messages"]]
        self.assertNotIn("system", roles)
        self.assertIn("user", roles)
        self.assertIn("assistant", roles)


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.cwd = tempfile.mkdtemp(prefix="tau-web-server-")
        self.session = make_session(self.cwd, [_text_message("hello from the script")])
        self.app = WebApp(self.session, model_runtime=self.session.model_runtime, host="127.0.0.1", port=0)
        self.server = create_server(self.app)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        shutil.rmtree(self.cwd, ignore_errors=True)

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=5) as response:
            return response.status, response.read().decode("utf-8")

    def post(self, path, payload):
        request = urllib.request.Request(
            self.base + path, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.loads(response.read().decode("utf-8"))

    def test_a_prompt_reaches_the_browser_as_events(self):
        collected = []
        done = threading.Event()

        def read():
            with urllib.request.urlopen(self.base + "/api/events", timeout=10) as response:
                for raw in response:
                    line = raw.decode("utf-8").strip()
                    if not line.startswith("data: "):
                        continue
                    collected.append(json.loads(line[len("data: ") :]))
                    if collected[-1]["type"] == "agent_end":
                        done.set()
                        return

        threading.Thread(target=read, daemon=True).start()
        time.sleep(0.2)
        self.post("/api/prompt", {"text": "say hello"})
        self.assertTrue(done.wait(5.0), f"no agent_end; saw {[e['type'] for e in collected]}")

        types = [event["type"] for event in collected]
        self.assertIn("agent_start", types)
        self.assertIn("message_end", types)
        texts = [
            block["text"]
            for event in collected
            if event["type"] == "message_end"
            for block in event["message"]["content"]
            if block.get("type") == "text"
        ]
        self.assertIn("hello from the script", texts)

    def test_the_shell_and_assets_are_served(self):
        status, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("<title>webtau</title>", body)
        _, script = self.get("/static/app.js")
        self.assertIn("renderMarkdown", script)
        _, stylesheet = self.get("/static/style.css")
        self.assertIn("--bg", stylesheet)
        _, highlighter = self.get("/static/highlight.min.js")
        self.assertIn("hljs", highlighter)
        self.assertIn("highlight.min.js", body)

    def test_traversal_out_of_the_static_directory_is_refused(self):
        self.assertIn(self.status_of("/static/../../coding_agent/config.py"), (403, 404))

    def test_an_unknown_route_is_a_json_404(self):
        self.assertEqual(self.status_of("/api/nope"), 404)

    def status_of(self, path):
        try:
            return self.get(path)[0]
        except urllib.error.HTTPError as error:
            error.close()
            return error.code

    def test_state_reports_the_run_and_the_transcript(self):
        self.post("/api/prompt", {"text": "say hello"})
        deadline = time.monotonic() + 5
        snapshot = {}
        while time.monotonic() < deadline:
            _, body = self.get("/api/state")
            snapshot = json.loads(body)
            roles = [message["role"] for message in snapshot["messages"]]
            if "assistant" in roles:
                break
            time.sleep(0.02)
        self.assertEqual([message["role"] for message in snapshot["messages"]][:2], ["user", "assistant"])
        self.assertFalse(snapshot["running"])

    def test_path_completion_lists_the_filesystem(self):
        os.mkdir(os.path.join(self.cwd, "src"))
        open(os.path.join(self.cwd, "file.txt"), "w").close()
        result = self.app.complete_path("fi")
        self.assertEqual([item["name"] for item in result["items"]], ["file.txt"])
        result = self.app.complete_path("./s")
        self.assertEqual(result["items"], [{"name": "src", "isDir": True}])
        result = self.app.complete_path("does-not-exist/")
        self.assertEqual(result["items"], [])
        _, body = self.get("/api/complete?path=fi")
        self.assertIn("file.txt", json.loads(body)["items"][0]["name"])

    def test_the_commands_route_lists_web_commands(self):
        _, body = self.get("/api/commands")
        payload = json.loads(body)
        names = [item["name"] for item in payload["commands"]]
        self.assertIn("/compact", names)
        self.assertIn("/new", names)
        self.assertIn("/abort", names)

    def test_the_sessions_route_reports_the_active_session(self):
        _, body = self.get("/api/sessions")
        payload = json.loads(body)
        self.assertTrue(payload["ok"])
        self.assertIn("sessions", payload)
        self.assertIn("current", payload)

    def test_a_session_can_be_switched_to_another_on_disk(self):
        session_dir = tempfile.mkdtemp(prefix="tau-web-switch-")
        try:
            first = make_session(
                self.cwd,
                [_text_message("first session reply")],
                session_manager=SessionManager.create(self.cwd, session_dir),
            )
            first.prompt("hello")

            def factory(session_manager):
                return make_session(
                    self.cwd,
                    [_text_message("second session reply")],
                    session_manager=session_manager,
                )

            app = WebApp(first, model_runtime=first.model_runtime, session_factory=factory, session_dir=session_dir)
            listing = app.sessions()
            self.assertEqual(listing["current"], first.session_file)
            self.assertEqual(len(listing["sessions"]), 1)

            result = app.switch_session(listing["sessions"][0]["path"])
            self.assertTrue(result["ok"], result)
            self.assertEqual(app.session.session_file, first.session_file)

            app.session.prompt("hello again")
            snapshot = build_state(app.session)
            texts = [
                block.get("text")
                for message in snapshot["messages"]
                for block in (message["content"] if isinstance(message["content"], list) else [message["content"]])
                if isinstance(block, dict) and block.get("type") == "text"
            ]
            self.assertIn("second session reply", texts)
        finally:
            shutil.rmtree(session_dir, ignore_errors=True)

    def test_an_image_attachment_reaches_the_session(self):
        import base64

        data = base64.b64encode(b"\x89PNG fake").decode("ascii")
        self.post("/api/prompt", {"text": "", "images": [{"data": data, "mimeType": "image/png"}]})
        deadline = time.monotonic() + 5
        snapshot = {}
        while time.monotonic() < deadline:
            _, body = self.get("/api/state")
            snapshot = json.loads(body)
            if snapshot["messages"]:
                break
            time.sleep(0.02)
        user = snapshot["messages"][0]
        blocks = user["content"] if isinstance(user["content"], list) else [user["content"]]
        images = [block for block in blocks if block.get("type") == "image"]
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0]["data"], data)
        self.assertEqual(images[0]["mimeType"], "image/png")

    def test_a_non_image_attachment_is_rejected(self):
        request = urllib.request.Request(
            self.base + "/api/prompt",
            data=json.dumps({"text": "hi", "images": [{"data": "x", "mimeType": "text/plain"}]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            urllib.request.urlopen(request, timeout=5)
            self.fail("expected HTTP 400")
        except urllib.error.HTTPError as error:
            payload = json.loads(error.read().decode("utf-8"))
            self.assertIn("Not an image", payload["error"])
    def test_tools_can_be_switched_from_the_browser(self):
        result = self.post("/api/tools", {"tools": ["read"]})
        self.assertTrue(result["ok"])
        _, body = self.get("/api/state")
        self.assertEqual(json.loads(body)["tools"]["active"], ["read"])
    def test_abort_is_a_post_route(self):
        self.assertEqual(self.status_of_post("/api/abort", {}), 200)

    def status_of_post(self, path, payload):
        request = urllib.request.Request(self.base + path, data=json.dumps(payload).encode("utf-8"))
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status
        except urllib.error.HTTPError as error:
            error.close()
            return error.code

    def test_a_tool_change_announces_only_the_header(self):
        collected = []
        done = threading.Event()

        def read():
            with urllib.request.urlopen(self.base + "/api/events", timeout=10) as response:
                for raw in response:
                    line = raw.decode("utf-8").strip()
                    if not line.startswith("data: "):
                        continue
                    collected.append(json.loads(line[len("data: ") :]))
                    if collected[-1]["type"] == "meta":
                        done.set()
                        return

        threading.Thread(target=read, daemon=True).start()
        time.sleep(0.2)
        self.post("/api/tools", {"tools": ["read", "write"]})
        self.assertTrue(done.wait(5.0), f"no meta event; saw {[e['type'] for e in collected]}")
        meta = collected[-1]["meta"]
        self.assertEqual(meta["tools"]["active"], ["read", "write"])
        self.assertNotIn("messages", meta)

if __name__ == "__main__":
    unittest.main()
