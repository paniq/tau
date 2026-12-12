"""Port of tau-mcp/src/transports/streamable-http.ts.

POSTs JSON-RPC messages to the server URL, accepts `application/json` or
`text/event-stream` responses, tracks the `Mcp-Session-Id`, and keeps the
server-to-client GET stream open with reconnect backoff. OAuth sign-in is
not ported: a 401 surfaces as McpAuthRequiredError.
"""

from __future__ import annotations

import http.client
import json
import socket
import ssl
import threading
import time
from typing import Optional
from urllib.parse import urlparse

from .base import DEFAULT_MAX_MESSAGE_BYTES, TransportEvents
from ..jsonrpc import (
    JSON_RPC_ERROR_CODES,
    is_json_rpc_notification,
    is_json_rpc_request,
    is_json_rpc_response,
    normalize_own_request_id,
    parse_json_rpc_message,
)

MAX_ERROR_BODY_BYTES = 8 * 1024
ERROR_MESSAGE_BODY_CHARS = 500
DEFAULT_RECONNECT_INITIAL_DELAY_MS = 1_000
DEFAULT_RECONNECT_MAX_DELAY_MS = 30_000
DEFAULT_RECONNECT_MAX_RETRIES = 5


class McpHttpError(Exception):
    def __init__(self, status: int, message: str, body: str = ""):
        super().__init__(message)
        self.status = status
        self.body = body


class McpAuthRequiredError(McpHttpError):
    def __init__(self, body: str = "", www_authenticate: Optional[str] = None):
        super().__init__(401, "MCP server requires authentication", body)
        self.www_authenticate = www_authenticate


class McpSessionExpiredError(McpHttpError):
    def __init__(self, body: str = ""):
        super().__init__(404, "MCP session expired", body)


class _AbortController:
    """Flag + listeners; aborting also closes any live socket to break blocking reads."""

    def __init__(self):
        self._aborted = False
        self._listeners: list = []
        self._lock = threading.Lock()
        self._sockets: list = []

    @property
    def aborted(self) -> bool:
        return self._aborted

    def abort(self):
        with self._lock:
            if self._aborted:
                return
            self._aborted = True
            listeners = list(self._listeners)
            sockets = list(self._sockets)
            self._sockets.clear()
        for listener in listeners:
            try:
                listener()
            except Exception:
                pass
        for sock in sockets:
            try:
                sock.close()
            except OSError:
                pass

    def add_listener(self, listener):
        with self._lock:
            if self._aborted:
                return
            self._listeners.append(listener)

    def register_socket(self, sock):
        with self._lock:
            if self._aborted:
                try:
                    sock.close()
                except OSError:
                    pass
                return
            self._sockets.append(sock)

    def unregister_socket(self, sock):
        with self._lock:
            if sock in self._sockets:
                self._sockets.remove(sock)


class _SseParser:
    """SSE field parser tracking event/data/id/retry, per the WHATWG stream rules."""

    def __init__(self, on_event, on_id=None, on_retry=None):
        self._pending = ""
        self._skip_leading_lf = False
        self._event: Optional[str] = None
        self._data: list = []
        self._on_event = on_event
        self._on_id = on_id
        self._on_retry = on_retry

    def push(self, text: str):
        start = 1 if self._skip_leading_lf and text.startswith("\n") else 0
        if text:
            self._skip_leading_lf = False
        i = start
        while i < len(text):
            char = text[i]
            if char != "\r" and char != "\n":
                i += 1
                continue
            self._process_line(self._pending + text[start:i])
            self._pending = ""
            if char == "\r":
                if i + 1 == len(text):
                    self._skip_leading_lf = True
                elif text[i + 1] == "\n":
                    i += 1
            start = i + 1
            i = start
        self._pending += text[start:]

    def end(self):
        if self._pending:
            self._process_line(self._pending)
            self._pending = ""
        self._dispatch()

    def _process_line(self, line: str):
        if line == "":
            self._dispatch()
            return
        if line.startswith(":"):
            return
        colon = line.find(":")
        if colon < 0:
            field_name, value = line, ""
        else:
            field_name, value = line[:colon], line[colon + 1 :]
        if value.startswith(" "):
            value = value[1:]
        if field_name == "data":
            self._data.append(value)
        elif field_name == "event":
            self._event = value
        elif field_name == "id" and "\0" not in value:
            if self._on_id:
                self._on_id(value)
        elif field_name == "retry" and value.isdigit():
            if self._on_retry:
                self._on_retry(int(value))

    def _dispatch(self):
        if not self._data:
            self._event = None
            return
        data = "\n".join(self._data)
        self._on_event({"event": self._event, "data": data})
        self._event = None
        self._data = []


def _content_type(headers) -> Optional[str]:
    for name, value in headers.items():
        if name.lower() == "content-type":
            return value.split(";", 1)[0].strip().lower()
    return None


def _header(headers, name: str) -> Optional[str]:
    for key, value in headers.items():
        if key.lower() == name:
            return value
    return None


def _describe_http_failure(status: int, body: str) -> str:
    text = body.strip()
    snippet = text[: ERROR_MESSAGE_BODY_CHARS - 3] + "..." if len(text) > ERROR_MESSAGE_BODY_CHARS else text
    return f"MCP HTTP request failed with status {status}" + (f": {snippet}" if snippet else "")


def _connect(parsed, timeout: Optional[float]):
    if parsed.scheme == "https":
        return http.client.HTTPSConnection(
            parsed.hostname, parsed.port, timeout=timeout, context=ssl.create_default_context()
        )
    return http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=timeout)


class StreamableHttpTransport(TransportEvents):
    def __init__(
        self,
        url: str,
        headers: Optional[dict] = None,
        open_get_stream: bool = True,
        max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
        reconnect_initial_delay_ms: int = DEFAULT_RECONNECT_INITIAL_DELAY_MS,
        reconnect_max_delay_ms: int = DEFAULT_RECONNECT_MAX_DELAY_MS,
        reconnect_max_retries: int = DEFAULT_RECONNECT_MAX_RETRIES,
        timeout_ms: Optional[int] = None,
    ):
        super().__init__()
        self.url = url
        self._parsed = urlparse(url)
        self.options_headers = dict(headers or {})
        self.open_get_stream = open_get_stream
        self.max_message_bytes = max_message_bytes
        self.reconnect_initial_delay_ms = reconnect_initial_delay_ms
        self.reconnect_max_delay_ms = reconnect_max_delay_ms
        self.reconnect_max_retries = reconnect_max_retries
        self.timeout_ms = timeout_ms
        self.session_id: Optional[str] = None
        self.protocol_version: Optional[str] = None
        self._controller = _AbortController()
        self._started = False
        self._closed = False
        self._get_stream_started = False
        self._lock = threading.Lock()

    def set_protocol_version(self, version: str):
        self.protocol_version = version

    def start(self):
        if self._started:
            raise Exception("MCP Streamable HTTP transport already started")
        if self._closed:
            raise Exception("MCP connection closed")
        self._started = True

    # -- connection handling

    def _open(self, method: str, path: str, headers: dict, body: Optional[bytes] = None):
        timeout = (self.timeout_ms / 1000) if self.timeout_ms else None
        conn = _connect(self._parsed, timeout)
        self._controller.register_socket(getattr(conn, "sock", None))
        try:
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
        except Exception:
            self._controller.unregister_socket(getattr(conn, "sock", None))
            conn.close()
            raise
        self._controller.unregister_socket(getattr(conn, "sock", None))
        return conn, response

    def _build_headers(self, extra: dict) -> dict:
        headers = dict(self.options_headers)
        headers.update(extra)
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if self.protocol_version:
            headers["MCP-Protocol-Version"] = self.protocol_version
        return headers

    def _capture_session(self, response):
        session = _header(response.getheaders(), "mcp-session-id")
        if session:
            self.session_id = session

    def _check_response(self, response, body_reader=None):
        if response.status < 400:
            return
        body = ""
        if body_reader is not None:
            try:
                body = body_reader(MAX_ERROR_BODY_BYTES)
            except Exception:
                body = ""
        if response.status == 401:
            raise McpAuthRequiredError(body, _header(response.getheaders(), "www-authenticate"))
        if response.status == 404 and self.session_id:
            raise McpSessionExpiredError(body)
        raise McpHttpError(response.status, _describe_http_failure(response.status, body), body)

    def send(self, message: dict):
        if not self._started or self._closed:
            raise Exception("MCP connection closed")
        is_request = is_json_rpc_request(message)
        payload = json.dumps(message, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        headers = self._build_headers(
            {
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
                "Content-Length": str(len(payload)),
            }
        )
        path = self._parsed.path or "/"
        if self._parsed.query:
            path += "?" + self._parsed.query
        try:
            conn, response = self._open("POST", path, headers, payload)
        except Exception as error:
            raise Exception(f"MCP HTTP request failed: {error}") from error

        try:
            self._check_response(response, lambda limit: self._read_body(response, limit))
            self._capture_session(response)

            if not is_request:
                # Notifications and responses are acknowledged with 202 and carry no reply.
                self._read_body(response, 0)
                if is_json_rpc_notification(message) and message.get("method") == "notifications/initialized":
                    self._start_get_stream()
                return

            if response.status in (202, 204):
                raise McpHttpError(response.status, f"MCP server accepted request {message.get('method')} without a response")
            content_type = _content_type(response.getheaders())
            if content_type == "application/json":
                text = self._read_body(response, self.max_message_bytes)
                body = json.loads(text)
                for item in body if isinstance(body, list) else [body]:
                    self.emit_message(parse_json_rpc_message(item))
                return
            if content_type == "text/event-stream":
                threading.Thread(
                    target=self._consume_response_stream, args=(conn, response, message.get("id")), daemon=True
                ).start()
                return
            self._read_body(response, 0)
            raise McpHttpError(response.status, f"Unsupported MCP response content type: {content_type or 'missing'}")
        except McpHttpError:
            conn.close()
            raise
        except Exception:
            conn.close()
            raise

    def _read_body(self, response, limit: int) -> str:
        """Read the response body, capped at `limit` bytes (0 discards)."""
        if limit == 0:
            try:
                while response.read(65536):
                    pass
            except Exception:
                pass
            return ""
        chunks: list = []
        total = 0
        try:
            while True:
                chunk = response.read(65536)
                if not chunk:
                    break
                if total + len(chunk) > limit:
                    chunk = chunk[: max(0, limit - total)]
                    chunks.append(chunk)
                    break
                chunks.append(chunk)
                total += len(chunk)
        except Exception:
            pass
        return b"".join(chunks).decode("utf-8", errors="replace")

    def _consume_sse(self, response, cursor: dict, on_message=None):
        def on_event(event):
            cursor["received"] = True
            data = event["data"]
            if not data.strip() or (event.get("event") is not None and event["event"] != "message"):
                return
            try:
                message = parse_json_rpc_message(json.loads(data))
            except Exception as error:
                self.emit_error(error)
                return
            if on_message:
                on_message(message)
            self.emit_message(message)

        parser = _SseParser(
            on_event,
            on_id=lambda event_id: cursor.update(last_event_id=event_id),
            on_retry=lambda delay: cursor.update(retry_ms=delay),
        )
        try:
            while True:
                chunk = response.read1(65536)
                if not chunk:
                    break
                parser.push(chunk.decode("utf-8", errors="replace"))
            parser.end()
        finally:
            try:
                response.close()
            except Exception:
                pass

    def _consume_response_stream(self, conn, response, request_id):
        cursor = {"last_event_id": None, "retry_ms": None, "received": False}
        answered = {"value": False}

        def on_message(message):
            if is_json_rpc_response(message) and normalize_own_request_id(message.get("id")) == request_id:
                answered["value"] = True

        try:
            self._consume_sse(response, cursor, on_message)
        except Exception:
            pass
        if answered["value"] or self._closed:
            return
        self.emit_message(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {
                    "code": JSON_RPC_ERROR_CODES["internalError"],
                    "message": "MCP response stream failed: stream ended without a response",
                },
            }
        )

    def _start_get_stream(self):
        if not self.open_get_stream or self._get_stream_started or self._closed:
            return
        self._get_stream_started = True
        threading.Thread(target=self._run_get_stream, daemon=True).start()

    def _run_get_stream(self):
        cursor = {"last_event_id": None, "retry_ms": None, "received": False}
        attempt = 0
        while not self._closed and not self._controller.aborted:
            try:
                conn, response = self._open_get(cursor["last_event_id"])
            except _NoGetStream:
                # The server does not offer a GET stream.
                return
            except McpHttpError as error:
                if not self._is_retryable(error):
                    self.emit_error(error)
                    return
                conn = None
                response = None
            except Exception as error:
                if self._closed:
                    return
                if not self._is_retryable(error):
                    self.emit_error(error)
                    return
                conn = None
                response = None
            if response is not None:
                self._capture_session(response)
                content_type = _content_type(response.getheaders())
                if content_type != "text/event-stream":
                    self._read_body(response, 0)
                    conn.close()
                    self.emit_error(
                        McpHttpError(response.status, f"Unsupported MCP GET response content type: {content_type or 'missing'}")
                    )
                    return
                opened_at = time.monotonic()
                try:
                    self._consume_sse(response, cursor)
                except Exception:
                    pass
                if cursor["received"] or time.monotonic() - opened_at > self.reconnect_max_delay_ms / 1000:
                    attempt = 0
                conn.close()
            cursor["received"] = False
            if attempt >= self.reconnect_max_retries:
                self.emit_error(Exception("MCP server-to-client stream dropped and could not be reopened"))
                return
            delay = self._reconnect_delay(attempt, cursor.get("retry_ms"))
            attempt += 1
            if not self._sleep(delay):
                return

    def _open_get(self, last_event_id: Optional[str]):
        headers = self._build_headers({"Accept": "text/event-stream"})
        if last_event_id:
            headers["Last-Event-ID"] = last_event_id
        path = self._parsed.path or "/"
        if self._parsed.query:
            path += "?" + self._parsed.query
        try:
            conn, response = self._open("GET", path, headers)
        except McpHttpError:
            raise
        except Exception as error:
            raise Exception(f"MCP GET stream failed: {error}") from error
        if response.status == 405:
            self._read_body(response, 0)
            conn.close()
            raise _NoGetStream()
        self._check_response(response, lambda limit: self._read_body(response, limit))
        return conn, response

    def _is_retryable(self, error) -> bool:
        if isinstance(error, McpHttpError):
            status = error.status
            return status == 408 or status == 429 or status >= 500
        if isinstance(error, _NoGetStream):
            return False
        return isinstance(error, (OSError, socket.timeout, ConnectionError))

    def _reconnect_delay(self, attempt: int, server_delay_ms) -> float:
        if server_delay_ms is not None:
            return server_delay_ms / 1000
        initial = self.reconnect_initial_delay_ms / 1000
        return min(initial * (2**attempt), self.reconnect_max_delay_ms / 1000)

    def _sleep(self, seconds: float) -> bool:
        """False when the transport closed while waiting."""
        event = threading.Event()
        self._controller.add_listener(event.set)
        if event.wait(seconds):
            return False
        return not self._closed
    def close(self):
        if self._closed:
            return
        self._closed = True
        self._controller.abort()
        if self._started and self.session_id:
            # Best effort: the session expires on the server anyway.
            try:
                path = self._parsed.path or "/"
                if self._parsed.query:
                    path += "?" + self._parsed.query
                conn = _connect(self._parsed, 1.0)
                conn.request("DELETE", path, headers=self._build_headers({}))
                conn.getresponse().read()
                conn.close()
            except Exception:
                pass
        self.emit_close()


class _NoGetStream(Exception):
    pass