"""Port of tau-mcp/src/protocol/jsonrpc.ts."""

from __future__ import annotations

import json
import re
from typing import Any

JSON_RPC_ERROR_CODES = {
    "parseError": -32700,
    "invalidRequest": -32600,
    "methodNotFound": -32601,
    "invalidParams": -32602,
    "internalError": -32603,
}

_OWN_REQUEST_ID = re.compile(r"^(0|[1-9]\d*)$")


def normalize_own_request_id(request_id) -> Any:
    """Servers may echo integer ids back as strings ("1" for 1); map those to the integer."""
    if isinstance(request_id, str) and _OWN_REQUEST_ID.match(request_id):
        return int(request_id)
    return request_id


def is_object(value) -> bool:
    return isinstance(value, dict)


def to_error(value) -> Exception:
    return value if isinstance(value, Exception) else Exception(str(value))


def is_json_rpc_id(value) -> bool:
    return isinstance(value, (str, int)) and not isinstance(value, bool)


def is_json_rpc_request(message) -> bool:
    return (
        is_object(message)
        and message.get("jsonrpc") == "2.0"
        and is_json_rpc_id(message.get("id"))
        and isinstance(message.get("method"), str)
    )


def is_json_rpc_notification(message) -> bool:
    return (
        is_object(message)
        and message.get("jsonrpc") == "2.0"
        and "id" not in message
        and isinstance(message.get("method"), str)
    )


def is_json_rpc_response(message) -> bool:
    if not is_object(message) or message.get("jsonrpc") != "2.0" or not is_json_rpc_id(message.get("id")):
        return False
    if "result" in message:
        return "error" not in message
    if "error" not in message or not is_object(message["error"]):
        return False
    error = message["error"]
    return isinstance(error.get("code"), (int, float)) and not isinstance(error.get("code"), bool) and isinstance(
        error.get("message"), str
    )


def parse_json_rpc_message(value) -> dict:
    if is_json_rpc_request(value) or is_json_rpc_notification(value) or is_json_rpc_response(value):
        return value
    raise McpError(JSON_RPC_ERROR_CODES["invalidRequest"], "Invalid JSON-RPC message")


class McpError(Exception):
    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code = code
        self.data = data


class McpConnectionClosedError(Exception):
    def __init__(self, message: str = "MCP connection closed"):
        super().__init__(message)


class McpTimeoutError(Exception):
    def __init__(self, timeout_ms: float):
        super().__init__(f"MCP request timed out after {timeout_ms}ms")
        self.timeout_ms = timeout_ms


class McpAbortError(Exception):
    def __init__(self, message: str = "MCP request aborted"):
        super().__init__(message)


def dumps_message(message: dict) -> str:
    return json.dumps(message, separators=(",", ":"), ensure_ascii=False)