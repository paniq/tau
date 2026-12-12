"""Port of tau-mcp/src/config.ts + tau-coding-agent core/mcp-servers.ts (validation subset).

OAuth is not ported: `oauth` fields validate their shape but sign-in is refused at connect
time with a clear message.
"""

from __future__ import annotations

import re
from typing import Optional
from urllib.parse import urlparse

SERVER_NAME = re.compile(r"^[A-Za-z0-9_-]+$")
LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "[::1]")

# The exposures a server or tool may have, as validated configs name them.
MCP_EXPOSURES = ("codemode", "deferred", "direct", "hidden")
MCP_EXPOSURE_ALIASES = {"codemode-deferred": "codemode"}

# Regular expression for a tool name pattern where `*` matches any characters.
_PATTERN_ESCAPE = re.compile(r"[.+?^${}()|\[\]\\]")


def tool_pattern_regexp(pattern: str) -> "re.Pattern":
    source = ".*".join(_PATTERN_ESCAPE.sub(lambda match: "\\" + match.group(0), part) for part in pattern.split("*"))
    return re.compile(f"^{source}$")


def create_tool_name_matcher(entries):
    """Whether a tool name matches any of the entries, each an exact name or a pattern."""
    names = {entry for entry in entries if "*" not in entry}
    patterns = [tool_pattern_regexp(entry) for entry in entries if "*" in entry]

    def matches(name: str) -> bool:
        return name in names or any(pattern.match(name) for pattern in patterns)

    return matches


def get_mcp_tool_exposure(config: dict, tool_name: str) -> str:
    """Exposure of one tool of a server: its `toolExposure` entry, else the server's `exposure`."""
    overrides = config.get("toolExposure") or {}
    exact = overrides.get(tool_name)
    if exact is not None:
        return exact
    for pattern, exposure in overrides.items():
        if "*" in pattern and tool_pattern_regexp(pattern).match(tool_name):
            return exposure
    return config.get("exposure") or "codemode"


def is_object(value) -> bool:
    return isinstance(value, dict)


def is_string_record(value) -> bool:
    return is_object(value) and all(isinstance(entry, str) for entry in value.values())


def validate_mcp_server_config(name: str, raw) -> dict:
    """Validate one entry of the `mcpServers` shape. Returns the config (exposure aliases
    resolved), or raises ValueError with the error message."""
    if not SERVER_NAME.match(name):
        raise ValueError(f'invalid server name "{name}" (use letters, digits, "_" and "-")')
    if not is_object(raw):
        raise ValueError(f'server "{name}" must be an object')
    raw = _resolve_exposure_aliases(raw)
    error = _validate_base_fields(raw)
    if error:
        raise ValueError(f'server "{name}": {error}')
    url = raw.get("url")
    command = raw.get("command")
    server_type = raw.get("type")
    if server_type == "sse":
        raise ValueError(f'server "{name}": legacy SSE transport is not supported; use the streamable HTTP URL')
    if isinstance(url, str) and server_type in (None, "http", "streamable-http"):
        error = _validate_http_fields(raw, url)
        if error:
            raise ValueError(f'server "{name}": {error}')
        return raw
    if isinstance(command, str) and server_type in (None, "stdio"):
        error = _validate_stdio_fields(raw)
        if error:
            raise ValueError(f'server "{name}": {error}')
        return raw
    raise ValueError(f'server "{name}" needs either "command" (stdio) or "url" (streamable HTTP)')


def _resolve_exposure_aliases(value: dict) -> dict:
    resolved = dict(value)
    if isinstance(resolved.get("exposure"), str):
        resolved["exposure"] = MCP_EXPOSURE_ALIASES.get(resolved["exposure"], resolved["exposure"])
    tool_exposure = resolved.get("toolExposure")
    if is_object(tool_exposure):
        resolved["toolExposure"] = {
            tool: MCP_EXPOSURE_ALIASES.get(entry, entry) if isinstance(entry, str) else entry
            for tool, entry in tool_exposure.items()
        }
    return resolved


def _validate_base_fields(entry: dict) -> Optional[str]:
    enabled = entry.get("enabled")
    if enabled is not None and not isinstance(enabled, bool):
        return "enabled must be a boolean"
    description = entry.get("description")
    if description is not None and not isinstance(description, str):
        return "description must be a string"
    timeout = entry.get("timeout")
    if timeout is not None and (not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not timeout > 0):
        return "timeout must be a positive number of seconds"
    protocol = entry.get("protocol")
    if protocol is not None and protocol != "auto":
        # The stateless revision is not ported.
        return 'protocol must be "auto"'
    exposure = entry.get("exposure")
    if exposure is not None and exposure not in MCP_EXPOSURES:
        return f"exposure must be one of {', '.join(repr(value) for value in MCP_EXPOSURES)}"
    tool_exposure = entry.get("toolExposure")
    if tool_exposure is not None:
        if not is_object(tool_exposure):
            return "toolExposure must map tool names to exposures"
        for tool, value in tool_exposure.items():
            if value not in MCP_EXPOSURES:
                return f'toolExposure "{tool}" must be one of {", ".join(MCP_EXPOSURES)}'
    return None


def _validate_http_fields(entry: dict, url: str) -> Optional[str]:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return "url must be an http or https URL"
    if entry.get("headers") is not None and not is_string_record(entry["headers"]):
        return "headers must map names to strings"
    error = _validate_oauth(entry.get("oauth"))
    if error:
        return error
    return check_auth(entry.get("auth"), url)


def _validate_stdio_fields(entry: dict) -> Optional[str]:
    args = entry.get("args")
    if args is not None and not (isinstance(args, list) and all(isinstance(arg, str) for arg in args)):
        return "args must be an array of strings"
    if entry.get("env") is not None and not is_string_record(entry["env"]):
        return "env must map names to strings"
    if entry.get("cwd") is not None and not isinstance(entry["cwd"], str):
        return "cwd must be a string"
    return None


def _validate_oauth(value) -> Optional[str]:
    if value is None:
        return None
    if not is_object(value):
        return "oauth must be an object"
    if value.get("clientId") is not None and not isinstance(value["clientId"], str):
        return "oauth.clientId must be a string"
    if value.get("clientSecret") is not None and not isinstance(value["clientSecret"], str):
        return "oauth.clientSecret must be a string"
    port = value.get("callbackPort")
    if port is not None and (not isinstance(port, int) or isinstance(port, bool) or port < 1 or port > 65535):
        return "oauth.callbackPort must be a port number"
    if value.get("scope") is not None and not isinstance(value["scope"], str):
        return "oauth.scope must be a string"
    if value.get("clientName") is not None and (
        not isinstance(value["clientName"], str) or not value["clientName"].strip()
    ):
        return "oauth.clientName must be a non-empty string"
    registration = value.get("clientRegistration")
    if registration is not None and registration not in ("auto", "dcr", "cimd"):
        return 'oauth.clientRegistration must be "auto", "dcr", or "cimd"'
    # OAuth sign-in is not ported; refuse configurations that would need it silently.
    return None


def is_mcp_server_override(entry) -> bool:
    """Whether an entry overrides a server defined elsewhere instead of defining one: it has no
    `command`, `url`, or `type`."""
    return (
        is_object(entry)
        and entry.get("command") is None
        and entry.get("url") is None
        and entry.get("type") is None
    )


def check_auth(auth, url: str) -> Optional[str]:
    """Checks `auth` of an HTTP server, which sends a provider's credential to `url`."""
    if auth is None:
        return None
    if not is_object(auth) or not isinstance(auth.get("provider"), str) or not auth["provider"]:
        return "auth.provider must be a provider name"
    parsed = urlparse(url)
    if parsed.scheme != "https" and parsed.hostname not in LOOPBACK_HOSTS:
        return "auth requires an https URL, or http on localhost, 127.0.0.1, or [::1]"
    return None