"""The webtau HTTP server: static assets, a JSON API, and an SSE event stream.

Standard library only. One thread per connection, so a long-lived event stream
never blocks a request. Requests are same-origin only and the server binds to
loopback by default; there is no authentication, so --host 0.0.0.0 exposes an
unauthenticated agent that can run bash in this directory.
"""

from __future__ import annotations

import json
import mimetypes
import os
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional
from urllib.parse import parse_qs, urlparse

from .hub import EventHub
from .serialize import jsonable
from .state import build_meta, build_state

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
MAX_BODY_BYTES = 32 * 1024 * 1024
KEEPALIVE_SECONDS = 15.0
WEB_COMMANDS = {
    "/help": "Show the available commands",
    "/new": "Start a new session",
    "/abort": "Interrupt the current run",
    "/compact": "Summarize the session so far",
    "/reload": "Reload the transcript from the session",
}


class WebApp:
    """Owns the session-facing operations the browser can trigger."""

    def __init__(self, session, model_runtime=None, host: str = "127.0.0.1", port: int = 0,
                 session_factory=None, session_dir: Optional[str] = None):
        self.session = session
        self.model_runtime = model_runtime
        self.host = host
        self.port = port
        self.session_factory = session_factory
        self.session_dir = session_dir
        self.hub = EventHub()
        self._session_unsubscribe = session.subscribe(self.hub.on_session_event)
        self._worker: Optional[threading.Thread] = None
        self._worker_lock = threading.Lock()
        self.server: Optional[ThreadingHTTPServer] = None

    # -- runs

    def submit(self, text: str, mode: str = "prompt", images=None) -> dict:
        text = (text or "").strip()
        blocks, error = _image_blocks(images)
        if error:
            return {"ok": False, "error": error}
        if not text and not blocks:
            return {"ok": False, "error": "Empty prompt"}
        if self.session.is_streaming or mode in ("steer", "follow-up"):
            return self._queue(text, mode, blocks)
        with self._worker_lock:
            if self._worker is not None and self._worker.is_alive():
                return self._queue(text, mode, blocks)
            self._worker = threading.Thread(target=self._run_prompt, args=(text, blocks), daemon=True, name="webtau-prompt")
            self._worker.start()
        return {"ok": True, "mode": "prompt"}

    def _queue(self, text: str, mode: str, blocks: list) -> dict:
        message = _user_message(text, blocks)
        if mode == "follow-up":
            self.session.follow_up(message)
        else:
            self.session.steer(message)
        self.hub.publish({"type": "queued", "kind": mode, "text": text, "images": len(blocks)})
        return {"ok": True, "mode": mode}

    def _run_prompt(self, text: str, blocks: list):
        try:
            self.session.prompt(text, images=blocks or None)
        except Exception as error:
            self.hub.publish({"type": "error", "message": str(error)})
        finally:
            self.hub.publish({"type": "state"})

    def abort(self) -> dict:
        self.session.abort()
        return {"ok": True}

    def set_model(self, model_label: Optional[str], thinking: Optional[str]) -> dict:
        model = self.session.agent.model
        if model_label:
            provider, _, model_id = model_label.partition("/")
            found = self.model_runtime.get_model(provider, model_id) if self.model_runtime else None
            if found is None:
                return {"ok": False, "error": f"Model not found: {model_label}"}
            model = found
        if thinking:
            self.session.set_model(model, thinking)
        else:
            self.session.set_model(model)
        self._publish_meta()
        return {"ok": True, "model": model_label or getattr(model, "id", None)}

    def set_tools(self, names: list) -> dict:
        self.session.set_active_tools_by_name(list(names or []))
        self._publish_meta()
        return {"ok": True, "tools": self.session.get_active_tool_names()}

    def rename(self, name: str) -> dict:
        self.session.session_manager.append_session_info(name)
        self._publish_meta()
        return {"ok": True}

    def compact(self, instructions: Optional[str]) -> dict:
        def run():
            try:
                self.session.compact(instructions or None)
                self.hub.publish({"type": "state"})
            except Exception as error:
                self.hub.publish({"type": "error", "message": str(error)})

        threading.Thread(target=run, daemon=True, name="webtau-compact").start()
        return {"ok": True}

    def sessions(self) -> dict:
        """Sessions on disk for this directory, newest first, plus the active one."""
        from ..coding_agent.session_manager import list_sessions_from_dir

        sessions = []
        directory = self.session_dir
        if directory:
            cwd = self.session.cwd
            for info in list_sessions_from_dir(directory):
                info_cwd = info.get("cwd") or ""
                if info_cwd and info_cwd != cwd:
                    continue
                sessions.append({
                    "path": info["path"],
                    "id": info.get("id"),
                    "name": info.get("name"),
                    "modified": info["modified"].isoformat() if info.get("modified") else None,
                    "messageCount": info.get("messageCount", 0),
                    "firstMessage": info.get("firstMessage", ""),
                })
        return {"ok": True, "sessions": sessions, "current": self.session.session_file}

    def switch_session(self, path) -> dict:
        if self.session_factory is None:
            return {"ok": False, "error": "session switching is not available"}
        busy = self.session.is_streaming or (self._worker is not None and self._worker.is_alive())
        if busy:
            return {"ok": False, "error": "wait for the current run to finish first"}
        from ..coding_agent.session_manager import SessionManager

        try:
            if path:
                session_manager = SessionManager.open(path, self.session_dir)
            else:
                session_manager = SessionManager.create(self.session.cwd, self.session_dir)
            new_session = self.session_factory(session_manager)
        except Exception as error:
            return {"ok": False, "error": str(error)}
        old_session = self.session
        if self._session_unsubscribe is not None:
            self._session_unsubscribe()
        self.session = new_session
        self._session_unsubscribe = new_session.subscribe(self.hub.on_session_event)
        self._worker = None
        try:
            old_session.dispose()
        except Exception:
            pass
        self.hub.publish({"type": "state"})
        return {"ok": True}

    def state(self) -> dict:
        return build_state(self.session, self.model_runtime)
    def commands(self) -> dict:
        """Slash-command candidates for the composer: web built-ins, skills, extensions."""
        items = [{"name": name, "description": description} for name, description in WEB_COMMANDS.items()]
        for skill in getattr(self.session, "skills", None) or []:
            items.append({"name": f"/skill:{skill.name}", "description": (skill.description or "")[:80]})
        host = getattr(self.session, "extension_host", None)
        if host is not None:
            try:
                for name, command in host.get_commands().items():
                    items.append({"name": f"/{name}", "description": (command.get("description") or "")[:80]})
            except Exception:
                pass
        return {"ok": True, "commands": items}

    def progress(self) -> dict:
        tracker = getattr(self.session, "progress", None)
        return {"ok": True, "progress": tracker.snapshot() if tracker is not None else {}}

    def complete_path(self, token: str) -> dict:
        """Filesystem candidates for a path-like token: directories first, capped."""
        cwd = self.session.cwd
        expanded = os.path.expanduser(token) if token.startswith("~") else token
        if not os.path.isabs(expanded):
            expanded = os.path.normpath(os.path.join(cwd, expanded))
        directory, prefix = os.path.split(expanded)
        items = []
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.name.startswith(prefix):
                        items.append({"name": entry.name, "isDir": entry.is_dir()})
        except OSError:
            return {"ok": True, "items": []}
        items.sort(key=lambda item: (not item["isDir"], item["name"].lower()))
        return {"ok": True, "items": items[:50]}
    def _publish_meta(self):
        """Header-only change: browsers update the controls without rebuilding the transcript."""
        self.hub.publish({"type": "meta", "meta": build_meta(self.session, self.model_runtime)})

    # -- lifecycle

    @property
    def bound_port(self) -> int:
        return self.server.server_address[1] if self.server else self.port

    @property
    def url(self) -> str:
        host = "127.0.0.1" if self.host in ("", "0.0.0.0", "::") else self.host
        return f"http://{host}:{self.bound_port}/"

    def serve_forever(self):
        assert self.server is not None
        try:
            self.server.serve_forever(poll_interval=0.2)
        except KeyboardInterrupt:
            pass
        finally:
            self.shutdown()

    def shutdown(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None


def _image_blocks(images) -> tuple:
    """Validate the browser-supplied attachment list into image content blocks."""
    blocks = []
    for item in images or []:
        if not isinstance(item, dict):
            return [], "Invalid image attachment"
        data = item.get("data")
        mime = item.get("mimeType") or ""
        if not isinstance(data, str) or not data:
            return [], "Invalid image attachment"
        if not mime.startswith("image/"):
            return [], f"Not an image: {mime or 'unknown type'}"
        blocks.append({"type": "image", "data": data, "mimeType": mime})
    return blocks, None


def _user_message(text: str, blocks: list = None) -> dict:
    from ..ai.types import now_ms

    content = [{"type": "text", "text": text}] if text else []
    return {"role": "user", "content": content + list(blocks or []), "timestamp": now_ms()}

class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = "webtau/0.1"

    @property
    def app(self) -> WebApp:
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, fmt, *args):
        if os.environ.get("WEBTAU_VERBOSE"):
            super().log_message(fmt, *args)

    def do_GET(self):
        parsed = urlparse(self.path)
        route = parsed.path.rstrip("/") or "/"
        if route in ("/", "/index.html"):
            return self._send_file("index.html")
        if route.startswith("/api/state"):
            return self._send_json(200, self.app.state())
        if route == "/api/sessions":
            return self._send_json(200, self.app.sessions())
        if route == "/api/commands":
            return self._send_json(200, self.app.commands())
        if route == "/api/progress":
            return self._send_json(200, self.app.progress())
        if route == "/api/complete":
            token = (parse_qs(parsed.query).get("path") or [""])[0]
            return self._send_json(200, self.app.complete_path(token))
        if route == "/api/events":
            return self._send_events(parsed)
        if route.startswith("/static/"):
            return self._send_file(route[len("/static/") :])
        return self._send_json(404, {"ok": False, "error": f"no route: {route}"})

    def do_POST(self):
        route = urlparse(self.path).path.rstrip("/") or "/"
        body, error = self._read_json_body()
        if error:
            return self._send_json(400, {"ok": False, "error": error})
        try:
            if route == "/api/prompt":
                result = self.app.submit(body.get("text", ""), body.get("mode", "prompt"), body.get("images"))
            elif route == "/api/abort":
                result = self.app.abort()
            elif route == "/api/model":
                result = self.app.set_model(body.get("model"), body.get("thinking"))
            elif route == "/api/tools":
                result = self.app.set_tools(body.get("tools"))
            elif route == "/api/rename":
                result = self.app.rename(body.get("name", ""))
            elif route == "/api/compact":
                result = self.app.compact(body.get("instructions"))
            elif route == "/api/session":
                result = self.app.switch_session(body.get("path"))
            else:
                return self._send_json(404, {"ok": False, "error": f"no route: {route}"})
        except Exception as error:
            return self._send_json(500, {"ok": False, "error": str(error)})
        return self._send_json(200 if result.get("ok", True) else 400, result)

    # -- plumbing

    def _read_json_body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None, "invalid Content-Length"
        if length > MAX_BODY_BYTES:
            return None, "request body too large"
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}, None
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            return None, f"invalid JSON body: {error}"
        if not isinstance(parsed, dict):
            return None, "expected a JSON object"
        return parsed, None

    def _send_json(self, status: int, payload) -> None:
        body = json.dumps(jsonable(payload)).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, relative: str) -> None:
        path = os.path.realpath(os.path.join(STATIC_DIR, relative))
        if not path.startswith(os.path.realpath(STATIC_DIR) + os.sep):
            return self._send_json(403, {"ok": False, "error": "forbidden"})
        try:
            with open(path, "rb") as handle:
                body = handle.read()
        except OSError:
            return self._send_json(404, {"ok": False, "error": f"no such file: {relative}"})
        content_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type in ("application/javascript", "application/json"):
            content_type += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_events(self, parsed) -> None:
        query = parse_qs(parsed.query)
        raw_id = (query.get("lastEventId") or [self.headers.get("Last-Event-ID")])[0]
        try:
            last_id = int(raw_id) if raw_id else None
        except ValueError:
            last_id = None
        subscriber = self.app.hub.subscribe(last_id)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        try:
            while True:
                batch = subscriber.next_batch(timeout=KEEPALIVE_SECONDS)
                if not batch:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                chunks = []
                for envelope in batch:
                    chunks.append(f"id: {envelope['id']}\nevent: agent\ndata: {json.dumps(envelope['data'])}\n\n")
                self.wfile.write("".join(chunks).encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.app.hub.unsubscribe(subscriber)


def create_server(app: WebApp) -> ThreadingHTTPServer:
    class BoundServer(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    server = BoundServer((app.host, app.port), _Handler)
    server.app = app  # type: ignore[attr-defined]
    app.server = server
    return server


def free_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((host, 0))
        return probe.getsockname()[1]


def run_server(app: WebApp, open_in_browser: bool = True) -> None:
    if app.port == 0:
        app.port = free_port(app.host)
    server = create_server(app)
    print(f"webtau listening on {app.url}  (cwd: {app.session.cwd})", flush=True)
    if open_in_browser:
        from ..coding_agent.open_browser import open_browser

        threading.Timer(0.4, open_browser, args=(app.url,)).start()
    app.serve_forever()
