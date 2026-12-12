"""Port of tau-mcp/src/client.ts (classic handshake only).

Thread-based: `request()` blocks the calling thread on a condition variable
while transport reader threads settle pending requests. The stateless protocol
revision (2026-07-28), subscriptions, sampling, and elicitation are not
ported.
"""

from __future__ import annotations

import threading
from typing import Callable, Optional

from .jsonrpc import (
    JSON_RPC_ERROR_CODES,
    McpAbortError,
    McpConnectionClosedError,
    McpError,
    McpTimeoutError,
    is_json_rpc_notification,
    is_json_rpc_request,
    is_json_rpc_response,
    is_object,
    normalize_own_request_id,
    to_error,
)

DEFAULT_REQUEST_TIMEOUT_MS = 30_000
MAX_LIST_PAGES = 1_000
LATEST_PROTOCOL_VERSION = "2025-11-25"
SUPPORTED_PROTOCOL_VERSIONS = [LATEST_PROTOCOL_VERSION, "2025-06-18", "2025-03-26", "2024-11-05"]


def _validate_initialize_result(value) -> dict:
    if (
        not is_object(value)
        or not isinstance(value.get("protocolVersion"), str)
        or not is_object(value.get("capabilities"))
        or not is_object(value.get("serverInfo"))
        or not isinstance(value["serverInfo"].get("name"), str)
        or not isinstance(value["serverInfo"].get("version"), str)
        or (value.get("instructions") is not None and not isinstance(value.get("instructions"), str))
    ):
        raise McpError(JSON_RPC_ERROR_CODES["invalidRequest"], "Invalid MCP initialize result")
    return value


def _invalid(message: str) -> McpError:
    return McpError(JSON_RPC_ERROR_CODES["invalidRequest"], message)


def _validate_list_page(method: str, key: str, value, is_item) -> tuple:
    items = value.get(key) if is_object(value) else None
    if not is_object(value) or not isinstance(items, list):
        raise _invalid(f"Invalid MCP {method} result")
    for item in items:
        if not is_object(item) or not is_item(item):
            raise _invalid(f"Invalid entry in MCP {method} result")
    next_cursor = value.get("nextCursor")
    if next_cursor is None or next_cursor == "":
        next_cursor = None
    elif not isinstance(next_cursor, str):
        raise _invalid(f"Invalid MCP {method} cursor")
    return items, next_cursor


def _is_tool(tool) -> bool:
    return isinstance(tool.get("name"), str) and is_object(tool.get("inputSchema"))


def _is_resource(resource) -> bool:
    return isinstance(resource.get("uri"), str) and (
        resource.get("name") is None or isinstance(resource.get("name"), str)
    )


def _is_resource_template(template) -> bool:
    return isinstance(template.get("uriTemplate"), str) and (
        template.get("name") is None or isinstance(template.get("name"), str)
    )


def _validate_read_resource_result(value) -> dict:
    if not is_object(value) or not isinstance(value.get("contents"), list):
        raise _invalid("Invalid MCP resources/read result")
    for contents in value["contents"]:
        if (
            not is_object(contents)
            or not isinstance(contents.get("uri"), str)
            or (not isinstance(contents.get("text"), str) and not isinstance(contents.get("blob"), str))
        ):
            raise _invalid("Invalid contents in MCP resources/read result")
    return value


def _validate_call_tool_result(value) -> dict:
    if not is_object(value) or (value.get("content") is not None and not isinstance(value.get("content"), list)):
        raise McpError(JSON_RPC_ERROR_CODES["invalidRequest"], "Invalid MCP tools/call result")
    if value.get("content") is None:
        value = {**value, "content": []}
    return value


class _PendingRequest:
    def __init__(self, timeout_ms: float, on_progress=None):
        self.event = threading.Event()
        self.result = None
        self.error = None
        self.timeout_ms = timeout_ms
        self.on_progress = on_progress
        self.progress_token = None
        self.settled = False


class McpClient:
    def __init__(
        self,
        name: str,
        version: str,
        capabilities: Optional[dict] = None,
        request_timeout_ms: int = DEFAULT_REQUEST_TIMEOUT_MS,
        connect_timeout_ms: Optional[int] = None,
        roots: Optional[list] = None,
        protocol_version: Optional[str] = None,
    ):
        self.name = name
        self.version = version
        self.capabilities = dict(capabilities or {})
        if roots is not None and "roots" not in self.capabilities:
            self.capabilities["roots"] = {}
        self.request_timeout_ms = request_timeout_ms
        self.connect_timeout_ms = connect_timeout_ms if connect_timeout_ms is not None else request_timeout_ms
        self.roots = roots
        self._requested_protocol_version = protocol_version or LATEST_PROTOCOL_VERSION

        self.state = "idle"
        self._transport = None
        self._next_request_id = 1
        self._lock = threading.Lock()
        self._pending: dict = {}
        self._progress_requests: dict = {}
        self._request_handlers: dict[str, Callable] = {
            "ping": lambda params, signal: {},
        }
        if roots is not None:
            self._request_handlers["roots/list"] = lambda params, signal: {"roots": list(roots)}

        self.server_info = None
        self.server_capabilities = None
        self.instructions = None
        self.protocol_version = None
        self._disposers: list = []
        self._notification_listeners: dict = {}
        self._close_listeners: list = []
        self._error_listeners: list = []
    @property
    def connection_state(self) -> str:
        return self.state

    def connect(self, transport) -> dict:
        if self.state != "idle":
            raise Exception(f"Cannot connect MCP client in {self.state} state")
        self.state = "connecting"
        self._transport = transport
        self._disposers = [
            transport.on_message(self._handle_message),
            transport.on_error(self._emit_error),
            transport.on_close(self._handle_transport_close),
        ]
        try:
            transport.start()
            result = self._initialize(transport)
            self.state = "connected"
            return result
        except Exception:
            self.close()
            raise

    def _initialize(self, transport) -> dict:
        result = _validate_initialize_result(
            self._request_internal(
                "initialize",
                {
                    "protocolVersion": self._requested_protocol_version,
                    "capabilities": self.capabilities,
                    "clientInfo": {"name": self.name, "version": self.version},
                },
                timeout_ms=self.connect_timeout_ms,
                allow_connecting=True,
            )
        )
        if result["protocolVersion"] not in SUPPORTED_PROTOCOL_VERSIONS:
            raise Exception(f"MCP server selected unsupported protocol version {result['protocolVersion']}")
        self.protocol_version = result["protocolVersion"]
        self.server_info = result["serverInfo"]
        self.server_capabilities = result["capabilities"]
        self.instructions = result.get("instructions")
        setter = getattr(transport, "set_protocol_version", None)
        if setter:
            setter(result["protocolVersion"])
        self._notify_internal("notifications/initialized", None, allow_connecting=True)
        return result

    def request(self, method: str, params: Optional[dict] = None, timeout_ms: Optional[int] = None,
                signal=None, on_progress=None) -> object:
        transport = self._require_transport(False)
        return self._request_internal(
            method, params, timeout_ms=timeout_ms, allow_connecting=False,
            signal=signal, on_progress=on_progress,
        )

    def notify(self, method: str, params: Optional[dict] = None):
        self._notify_internal(method, params, allow_connecting=False)

    def set_request_handler(self, method: str, handler: Callable) -> Callable:
        self._request_handlers[method] = handler
        return lambda: self._request_handlers.pop(method, None)

    def ping(self, timeout_ms: Optional[int] = None):
        self.request("ping", timeout_ms=timeout_ms)

    def list_tools(self, timeout_ms: Optional[int] = None, signal=None) -> list:
        return self._list_all("tools/list", "tools", _is_tool, timeout_ms, signal)

    def list_resources(self, timeout_ms: Optional[int] = None, signal=None) -> list:
        items = self._list_all("resources/list", "resources", _is_resource, timeout_ms, signal)
        return [{**item, "name": item.get("name") or item["uri"]} for item in items]

    def list_resources_page(self, cursor: Optional[str] = None, timeout_ms: Optional[int] = None) -> dict:
        items, next_cursor = _validate_list_page(
            "resources/list", "resources",
            self.request("resources/list", {"cursor": cursor} if cursor else None, timeout_ms=timeout_ms),
            _is_resource,
        )
        result = {"resources": [{**item, "name": item.get("name") or item["uri"]} for item in items]}
        if next_cursor is not None:
            result["nextCursor"] = next_cursor
        return result

    def list_resource_templates(self, timeout_ms: Optional[int] = None, signal=None) -> list:
        try:
            items = self._list_all("resources/templates/list", "resourceTemplates", _is_resource_template, timeout_ms, signal)
        except McpError as error:
            if error.code == JSON_RPC_ERROR_CODES["methodNotFound"]:
                return []
            raise
        return [{**item, "name": item.get("name") or item["uriTemplate"]} for item in items]

    def list_resource_templates_page(self, cursor: Optional[str] = None, timeout_ms: Optional[int] = None) -> dict:
        try:
            value = self.request(
                "resources/templates/list", {"cursor": cursor} if cursor else None, timeout_ms=timeout_ms
            )
        except McpError as error:
            if error.code == JSON_RPC_ERROR_CODES["methodNotFound"]:
                return {"resourceTemplates": []}
            raise
        items, next_cursor = _validate_list_page(
            "resources/templates/list", "resourceTemplates", value, _is_resource_template
        )
        result = {"resourceTemplates": [{**item, "name": item.get("name") or item["uriTemplate"]} for item in items]}
        if next_cursor is not None:
            result["nextCursor"] = next_cursor
        return result

    def _list_all(self, method: str, key: str, is_item, timeout_ms: Optional[int], signal=None) -> list:
        items: list = []
        cursors: set = set()
        cursor = None
        for _ in range(MAX_LIST_PAGES):
            value = self.request(method, {"cursor": cursor} if cursor else None, timeout_ms=timeout_ms, signal=signal)
            page_items, next_cursor = _validate_list_page(method, key, value, is_item)
            items.extend(page_items)
            if next_cursor is None:
                return items
            if next_cursor in cursors:
                raise Exception(f"MCP {method} returned duplicate cursor: {next_cursor}")
            cursors.add(next_cursor)
            cursor = next_cursor
        raise Exception(f"MCP {method} exceeded {MAX_LIST_PAGES} pages")
    def read_resource(self, uri: str, timeout_ms: Optional[int] = None, signal=None) -> dict:
        return _validate_read_resource_result(
            self.request("resources/read", {"uri": uri}, timeout_ms=timeout_ms, signal=signal)
        )

    def call_tool(self, name: str, args: Optional[dict] = None, timeout_ms: Optional[int] = None,
                  signal=None, on_progress=None) -> dict:
        params = {"name": name}
        if args is not None:
            params["arguments"] = args
        return _validate_call_tool_result(
            self.request("tools/call", params, timeout_ms=timeout_ms, signal=signal, on_progress=on_progress)
        )

    def close(self):
        transport = self._transport
        self._transport = None
        self._dispose_transport_listeners()
        self._mark_closed(McpConnectionClosedError())
        if transport:
            try:
                transport.close()
            except Exception:
                pass

    # -- internals

    def _require_transport(self, allow_connecting):
        transport = self._transport
        if transport and (self.state == "connected" or (allow_connecting and self.state == "connecting")):
            return transport
        raise McpConnectionClosedError(f"MCP client is {self.state}")

    def _request_internal(self, method: str, params, timeout_ms: Optional[int], allow_connecting: bool,
                          signal=None, on_progress=None):
        transport = self._require_transport(allow_connecting)
        if signal is not None and getattr(signal, "aborted", False):
            raise McpAbortError()
        with self._lock:
            request_id = self._next_request_id
            self._next_request_id += 1
        effective_timeout = timeout_ms if timeout_ms is not None else self.request_timeout_ms
        entry = _PendingRequest(effective_timeout, on_progress)
        if on_progress is not None:
            entry.progress_token = request_id
        message = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            if on_progress is not None:
                params = {**params, "_meta": {**(params.get("_meta") or {}), "progressToken": request_id}}
            message["params"] = params

        with self._lock:
            self._pending[request_id] = entry
            if entry.progress_token is not None:
                self._progress_requests[entry.progress_token] = request_id

        timer = None
        abort_listener = None
        if 0 < effective_timeout < float("inf"):
            timer = threading.Timer(effective_timeout / 1000, lambda: self._on_timeout(request_id))
            timer.daemon = True
            timer.start()
        if signal is not None and method != "initialize":
            def abort_listener():
                self._cancel_pending(request_id, McpAbortError(), notify_server=True, reason="Aborted")
            signal.addEventListener(abort_listener)

        try:
            transport.send(message)
        except Exception as error:
            self._cleanup_request(request_id, entry, timer, abort_listener, signal)
            raise

        entry.event.wait()
        self._cleanup_request(request_id, entry, timer, abort_listener, signal)
        if entry.error is not None:
            raise entry.error
        return entry.result

    def _cleanup_request(self, request_id, entry, timer, abort_listener, signal):
        if timer:
            timer.cancel()
        if abort_listener and signal is not None:
            try:
                signal.removeEventListener(abort_listener)
            except Exception:
                pass
        with self._lock:
            self._pending.pop(request_id, None)
            if entry.progress_token is not None:
                self._progress_requests.pop(entry.progress_token, None)

    def _on_timeout(self, request_id):
        with self._lock:
            entry = self._pending.get(request_id)
        if entry and not entry.settled:
            self._cancel_pending(request_id, McpTimeoutError(entry.timeout_ms), notify_server=True, reason="Request timed out")

    def _cancel_pending(self, request_id, error, notify_server: bool, reason: Optional[str] = None):
        with self._lock:
            entry = self._pending.pop(request_id, None)
            if entry is None or entry.settled:
                return
            entry.error = error
            entry.settled = True
            entry.event.set()
        if notify_server and self._transport:
            try:
                self._transport.send(
                    {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": request_id, **({"reason": reason} if reason else {})}}
                )
            except Exception as send_error:
                self._emit_error(send_error)

    def _notify_internal(self, method: str, params, allow_connecting: bool):
        self._require_transport(allow_connecting).send(
            {"jsonrpc": "2.0", "method": method, **({"params": params} if params is not None else {})}
        )

    def _handle_message(self, message):
        if is_json_rpc_response(message):
            self._handle_response(message)
        elif is_json_rpc_request(message):
            threading.Thread(target=self._handle_incoming_request, args=(message,), daemon=True).start()
        elif is_json_rpc_notification(message):
            self._handle_notification(message.get("method"), message.get("params"))
        else:
            self._emit_error(_invalid("Received invalid JSON-RPC message"))

    def _handle_response(self, message):
        request_id = normalize_own_request_id(message.get("id"))
        with self._lock:
            entry = self._pending.get(request_id)
        if entry is None:
            self._emit_error(Exception(f"Received response for unknown MCP request {message.get('id')}"))
            return
        with self._lock:
            if entry.settled:
                return
            entry.settled = True
        if "error" in message:
            error_data = message["error"]
            entry.error = McpError(error_data.get("code"), error_data.get("message"), error_data.get("data"))
        else:
            entry.result = message.get("result")
        entry.event.set()

    def _handle_incoming_request(self, message):
        transport = self._transport
        if transport is None:
            return
        handler = self._request_handlers.get(message.get("method"))
        if handler is None:
            try:
                transport.send(
                    {
                        "jsonrpc": "2.0",
                        "id": message.get("id"),
                        "error": {
                            "code": JSON_RPC_ERROR_CODES["methodNotFound"],
                            "message": f"Method not found: {message.get('method')}",
                        },
                    }
                )
            except Exception as error:
                self._emit_error(error)
            return
        try:
            result = handler(message.get("params"), None)
            transport.send({"jsonrpc": "2.0", "id": message.get("id"), "result": result if result is not None else {}})
        except Exception as error:
            try:
                transport.send(
                    {
                        "jsonrpc": "2.0",
                        "id": message.get("id"),
                        "error": {"code": JSON_RPC_ERROR_CODES["internalError"], "message": str(error)},
                    }
                )
            except Exception as send_error:
                self._emit_error(send_error)

    def _handle_notification(self, method: str, params):
        if method == "notifications/progress":
            self._handle_progress(params)
        elif method == "notifications/cancelled":
            pass
        for listener in list(self._notification_listeners.get(method, ())):
            try:
                listener(params)
            except Exception as error:
                self._emit_error(error)


    def on_notification(self, method: str, listener: Callable) -> Callable:
        listeners = self._notification_listeners.setdefault(method, [])
        listeners.append(listener)

        def dispose():
            if listener in listeners:
                listeners.remove(listener)

        return dispose

    def _handle_progress(self, params):
        if not is_object(params):
            return
        token = params.get("progressToken")
        progress = params.get("progress")
        if not isinstance(progress, (int, float)):
            return
        request_id = self._progress_requests.get(normalize_own_request_id(token))
        if request_id is None:
            return
        with self._lock:
            entry = self._pending.get(request_id)
        if entry is None or not entry.settled:
            if entry and entry.on_progress:
                try:
                    entry.on_progress(params)
                except Exception as error:
                    self._emit_error(error)

    def _handle_transport_close(self):
        self._mark_closed(McpConnectionClosedError())

    def _mark_closed(self, error: Exception):
        was_closed = self.state == "closed"
        self.state = "closed"
        with self._lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for entry in pending:
            with self._lock:
                if entry.settled:
                    continue
                entry.settled = True
            entry.error = error
            entry.event.set()
        if was_closed:
            return
        for listener in list(self._close_listeners):
            try:
                listener()
            except Exception as listener_error:
                self._emit_error(listener_error)


    def on_close(self, listener: Callable) -> Callable:
        self._close_listeners.append(listener)
        return lambda: self._close_listeners.remove(listener) if listener in self._close_listeners else None

    def _emit_error(self, error):
        normalized = to_error(error)
        for listener in list(self._error_listeners):
            try:
                listener(normalized)
            except Exception:
                pass


    def on_error(self, listener: Callable) -> Callable:
        self._error_listeners.append(listener)
        return lambda: self._error_listeners.remove(listener) if listener in self._error_listeners else None

    def _dispose_transport_listeners(self):
        for dispose in self._disposers:
            try:
                dispose()
            except Exception:
                pass
        self._disposers = []


class McpInitializeRejectedError(Exception):
    """Kept for API parity: the port has no stateless-revision fallback, so
    a rejected `initialize` surfaces as the original error instead."""

    def __init__(self, message: str, rejection=None, discover_error=None):
        super().__init__(message)
        self.rejection = rejection
        self.discover_error = discover_error