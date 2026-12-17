"""Port of the built-in MCP integration (tau-coding-agent extensions/mcp), adapted to the port.

Connections run in background threads: the first prompt waits only for servers with `direct`
tools, and tool calls reconnect lazily when a connection dropped. Tools are registered as
`mcp__<server>__<tool>`; servers with resources are reached through the `list_mcp_resources`,
`list_mcp_resource_templates`, and `read_mcp_resource` tools.

Divergences from the node build (documented):
- OAuth sign-in for HTTP servers is not ported; a 401 fails the server with a clear message.
- Exposure follows the node build: `direct` tools are declared immediately, `codemode` and
  `deferred` tools are registered but not declared, and `tool_search` ranks them and
  activates the matches (the port has no codemode scripts, so tool_search is the only way
  to reach them). `toolExposure: "hidden"` removes single tools.
- The `mcp_servers` system prompt section lists the servers whose tools are not declared.
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import TYPE_CHECKING, Callable, Optional

from ..mcp import (
    McpClient,
    McpConnectionClosedError,
    StdioTransport,
    StreamableHttpTransport,
    create_mcp_tool_name,
    is_mcp_server_override,
    is_mcp_input_schema_declarable,
    limit_mcp_content,
    mcp_namespace,
    mcp_server_summary,
    normalize_mcp_input_schema,
    to_mcp_model_content,
    validate_mcp_server_config,
)
from ..mcp.config import get_mcp_tool_exposure
from ..mcp.model_content import save_to_temp_file
from ..mcp.transports.streamable_http import McpAuthRequiredError, McpHttpError
from .config import CONFIG_DIR_NAME, VERSION, get_agent_dir

if TYPE_CHECKING:  # pragma: no cover - annotation only
    from ..agent_core.agent_loop import AgentTool
from .config_values import resolve_config_value_or_throw
from .tool_search import (
    TOOL_SEARCH_PROMPT_SNIPPET,
    TOOL_SEARCH_TOOL_NAME,
    create_tool_search_tool,
    rank_documents,
    render_servers_section,
    tool_search_text,
)

DEFAULT_TIMEOUT_SECONDS = 60
STDERR_TAIL_CHARS = 2_000
CONNECT_RETRY_DELAYS_MS = [250, 1_000]
DEFAULT_STARTUP_WAIT_MS = 10_000

LIST_MCP_RESOURCES_TOOL = "list_mcp_resources"
LIST_MCP_RESOURCE_TEMPLATES_TOOL = "list_mcp_resource_templates"
READ_MCP_RESOURCE_TOOL = "read_mcp_resource"

RESOURCE_TOOL_NAMES = frozenset(
    {LIST_MCP_RESOURCES_TOOL, LIST_MCP_RESOURCE_TEMPLATES_TOOL, READ_MCP_RESOURCE_TOOL}
)


def is_mcp_tool_name(name: str) -> bool:
    return name.startswith("mcp__") or name in RESOURCE_TOOL_NAMES


def _expand_home(value: str) -> str:
    if value == "~":
        return os.path.expanduser("~")
    if value.startswith("~/"):
        return os.path.join(os.path.expanduser("~"), value[2:])
    return value


def _error_message(error) -> str:
    return str(error) if not isinstance(error, Exception) else str(error)


def _slice_tail(text: str, limit: int) -> str:
    return text[-limit:] if len(text) > limit else text


# ---------------------------------------------------------------------------------------
# Config loading (port of extensions/mcp/config.ts loadMcpConfig)
# ---------------------------------------------------------------------------------------


class McpServerEntry:
    def __init__(self, name: str, config: dict, source: str, scope: str, override: Optional[str] = None):
        self.name = name
        self.config = config
        self.source = source
        self.scope = scope
        self.override = override


class LoadedMcpConfig:
    def __init__(self):
        self.servers: list[McpServerEntry] = []
        self.errors: list[str] = []
        self.project_config: Optional[str] = None


def _read_config_file(path: str, scope: str, state: dict):
    if not os.path.exists(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as f:
            parsed = json.loads(f.read().lstrip("\ufeff"))
    except (OSError, ValueError) as error:
        state["errors"].append(f"{path}: {error}")
        return
    if not isinstance(parsed, dict) or (parsed.get("mcpServers") is not None and not isinstance(parsed.get("mcpServers"), dict)):
        state["errors"].append(f'{path}: expected an object with an "mcpServers" object')
        return
    servers: dict = state["servers"]
    for name, value in (parsed.get("mcpServers") or {}).items():
        if scope == "project" and is_mcp_server_override(value):
            base = servers.get(name)
            extra = [key for key in value if key not in ("enabled", "exposure", "toolExposure")]
            if base is None:
                state["errors"].append(f'{path}: server "{name}" needs "command" or "url", or a global server to override')
            elif extra:
                state["errors"].append(f'{path}: server "{name}": an override can only set enabled, exposure, toolExposure')
            else:
                try:
                    config = validate_mcp_server_config(name, {**base.config, **value})
                except ValueError as error:
                    state["errors"].append(f"{path}: {error}")
                else:
                    servers[name] = McpServerEntry(name, config, base.source, base.scope, override=path)
            continue
        try:
            config = validate_mcp_server_config(name, value)
        except ValueError as error:
            state["errors"].append(f"{path}: {error}")
            continue
        # Names that differ only in `-` and `_` would share a namespace.
        clash = next(
            (other for other in servers if other != name and mcp_namespace(other) == mcp_namespace(name)),
            None,
        )
        if clash:
            state["errors"].append(f'{path}: server "{name}" conflicts with "{clash}"')
            continue
        if scope == "project" and "url" in config and config.get("auth"):
            state["errors"].append(f'{path}: server "{name}": auth is only allowed in the global mcp.json')
            continue
        servers[name] = McpServerEntry(name, config, path, scope)


def load_mcp_config(agent_dir: str, cwd: str, project_trusted: bool) -> LoadedMcpConfig:
    """Load global and (when trusted) project MCP configuration. Disabled servers are included."""
    state: dict = {"servers": {}, "errors": []}
    _read_config_file(os.path.join(agent_dir, "mcp.json"), "global", state)
    project_config = os.path.join(cwd, CONFIG_DIR_NAME, "mcp.json") if project_trusted else None
    if project_config:
        _read_config_file(project_config, "project", state)
    loaded = LoadedMcpConfig()
    loaded.servers = list(state["servers"].values())
    loaded.errors = state["errors"]
    loaded.project_config = project_config
    return loaded


# ---------------------------------------------------------------------------------------
# Server connection (port of extensions/mcp/runtime.ts McpServerConnection)
# ---------------------------------------------------------------------------------------


def create_default_transport(entry: McpServerEntry, cwd: str):
    config = entry.config
    name = entry.name
    if "url" in config:
        return StreamableHttpTransport(
            url=config["url"],
            headers={key: resolve_config_value_or_throw(value, f'MCP server "{name}" header "{key}"')
                     for key, value in (config.get("headers") or {}).items()},
        )
    env = {
        key: resolve_config_value_or_throw(value, f'MCP server "{name}" env "{key}"')
        for key, value in (config.get("env") or {}).items()
    }
    return StdioTransport(
        command=_expand_home(config["command"]),
        args=[_expand_home(arg) for arg in config.get("args") or []],
        cwd=os.path.realpath(os.path.join(cwd, _expand_home(config.get("cwd") or "."))),
        env=env,
    )


def uses_oauth(entry: McpServerEntry) -> bool:
    """HTTP servers authenticate with OAuth unless the config supplies an `Authorization` header
    or `auth`. OAuth is not ported, so such servers fail at connect."""
    config = entry.config
    if "url" not in config or config.get("auth") or config.get("oauth"):
        return False
    return not any(key.lower() == "authorization" for key in (config.get("headers") or {}))


class McpServerConnection:
    """One configured server. Reconnects lazily when a call finds the connection gone."""

    def __init__(self, entry: McpServerEntry, cwd: str, on_tools: Callable, on_change: Optional[Callable] = None):
        self.entry = entry
        self.cwd = cwd
        self._on_tools = on_tools
        self._on_change = on_change
        self.state = "connecting"
        self.error: Optional[str] = None
        self.tools: list = []
        self.has_resources = False
        self.instructions: Optional[str] = None
        self._client: Optional[McpClient] = None
        self._lock = threading.Lock()
        self._closing = False
        self._opening: Optional[threading.Thread] = None

    @property
    def name(self) -> str:
        return self.entry.name

    @property
    def timeout_ms(self) -> int:
        return int(self.entry.config.get("timeout", DEFAULT_TIMEOUT_SECONDS) * 1000)

    def get_client(self) -> McpClient:
        with self._lock:
            if self._closing:
                raise Exception(f'MCP server "{self.name}" is shut down')
            if self._client is not None and self._client.connection_state == "connected":
                return self._client
            return self._open_locked()

    def _open_locked(self) -> McpClient:
        self.state = "connecting"
        self._changed()
        retries = list(CONNECT_RETRY_DELAYS_MS) if "url" in self.entry.config else []
        attempt = 0
        while True:
            stderr_tail = None
            try:
                return self._connect_once()
            except Exception as error:
                transport = getattr(self, "_last_transport", None)
                if transport is not None and hasattr(transport, "stderr"):
                    stderr_tail = _slice_tail(transport.stderr.strip(), STDERR_TAIL_CHARS) or None
                if uses_oauth(self.entry) and isinstance(error, McpAuthRequiredError):
                    self.state = "failed"
                    self.error = f'{self.name}: requires sign-in, which this build does not support (OAuth is not ported)'
                    self._changed()
                    raise Exception(f'MCP server "{self.name}" failed to connect: {self.error}')
                delay = retries[attempt] if attempt < len(retries) else None
                attempt += 1
                if delay is None or self._closing or not _is_transient(error):
                    self.state = "failed"
                    self.error = f"{_error_message(error)}\n{stderr_tail}" if stderr_tail else _error_message(error)
                    self._changed()
                    raise Exception(f'MCP server "{self.name}" failed to connect: {self.error}')
                time.sleep(delay / 1000)
                if self._closing:
                    self.state = "failed"
                    raise

    def _connect_once(self) -> McpClient:
        client = McpClient(
            name="tau",
            version=VERSION,
            request_timeout_ms=self.timeout_ms,
            roots=[{"uri": os.path.realpath(self.cwd), "name": os.path.basename(self.cwd)}],
        )
        transport = create_default_transport(self.entry, self.cwd)
        self._last_transport = transport
        client.connect(transport)
        client.on_notification("notifications/tools/list_changed", lambda params: self._refresh_tools(client))
        client.on_close(lambda: self._handle_client_close(client))
        # Servers without the tools capability do not answer tools/list.
        tools = client.list_tools(timeout_ms=self.timeout_ms) if (client.server_capabilities or {}).get("tools") else []
        if self._closing:
            client.close()
            raise Exception("shut down while connecting")
        self._client = client
        self.tools = tools
        self.has_resources = (client.server_capabilities or {}).get("resources") is not None
        instructions = (client.instructions or "").strip()
        self.instructions = instructions or None
        self.state = "connected"
        self.error = None
        self._on_tools(self)
        self._changed()
        return client

    def _refresh_tools(self, client: McpClient):
        try:
            tools = client.list_tools(timeout_ms=self.timeout_ms)
        except Exception as error:
            self.error = f"Failed to refresh tools: {_error_message(error)}"
            self._changed()
            return
        if self._client is not client or self._closing:
            return
        self.tools = tools
        self._on_tools(self)
        self._changed()

    def _handle_client_close(self, client: McpClient):
        if self._client is not client or self._closing:
            return
        self._client = None
        self.state = "disconnected"
        transport = getattr(self, "_last_transport", None)
        stderr = _slice_tail(transport.stderr.strip(), STDERR_TAIL_CHARS) if transport is not None and hasattr(transport, "stderr") else None
        self.error = f"Connection closed\n{stderr}" if stderr else "Connection closed"
        self._changed()

    def _changed(self):
        if self._on_change:
            try:
                self._on_change(self)
            except Exception:
                pass

    def with_client(self, run: Callable[[McpClient], object]):
        """Run a request, reconnecting when the connection is gone."""
        while True:
            client = self.get_client()
            try:
                return run(client)
            except (McpConnectionClosedError, Exception) as error:
                if not self._is_connection_lost(error):
                    raise
                with self._lock:
                    if self._client is client:
                        self._client = None
                self.state = "disconnected"
                self._changed()

    @staticmethod
    def _is_connection_lost(error) -> bool:
        return isinstance(error, (McpConnectionClosedError, OSError, BrokenPipeError))

    def call_tool(self, name: str, args: Optional[dict], timeout_ms: Optional[int] = None, signal=None, on_progress=None):
        def run(client):
            return client.call_tool(name, args, timeout_ms=timeout_ms, signal=signal, on_progress=on_progress)

        return self.with_client(run)

    def read_resource(self, uri: str, timeout_ms: Optional[int] = None, signal=None):
        def run(client):
            return client.read_resource(uri, timeout_ms=timeout_ms, signal=signal)

        return self.with_client(run)

    def resources_page(self, cursor, timeout_ms: Optional[int] = None):
        def run(client):
            return client.list_resources_page(cursor, timeout_ms=timeout_ms)

        return self.with_client(run)

    def resource_templates_page(self, cursor, timeout_ms: Optional[int] = None):
        def run(client):
            return client.list_resource_templates_page(cursor, timeout_ms=timeout_ms)

        return self.with_client(run)

    def all_resources(self, timeout_ms: Optional[int] = None):
        def run(client):
            return client.list_resources(timeout_ms=timeout_ms)

        return self.with_client(run)

    def all_resource_templates(self, timeout_ms: Optional[int] = None):
        def run(client):
            return client.list_resource_templates(timeout_ms=timeout_ms)

        return self.with_client(run)

    def close(self):
        self._closing = True
        self.state = "closed"
        self._changed()
        client = self._client
        self._client = None
        if client:
            try:
                client.close()
            except Exception:
                pass


def _is_transient(error) -> bool:
    if isinstance(error, McpHttpError):
        return error.status == 408 or error.status == 429 or (error.status >= 500 and error.status != 501)
    return isinstance(error, (ConnectionError, TimeoutError, OSError))


# ---------------------------------------------------------------------------------------
# Tool conversion (port of extensions/mcp/tools.ts convertMcpResult)
# ---------------------------------------------------------------------------------------


def convert_mcp_result(server: str, tool: str, result: dict, readable_resources: bool = False) -> dict:
    """Convert an MCP result to a tau tool result dict (content/details/structuredContent/isError)."""
    from ..ai.types import ImageContent, TextContent

    converted = to_mcp_model_content(
        server,
        result,
        save_output=save_to_temp_file,
        read_resource_tool=READ_MCP_RESOURCE_TOOL if readable_resources else None,
    )
    if result.get("isError") and not any(block.get("type") == "text" and block.get("text") for block in converted):
        converted.append({"type": "text", "text": f"MCP tool {server}/{tool} returned an error"})
    limited = limit_mcp_content(converted, save_to_temp_file)
    content = []
    for block in limited["content"]:
        if block.get("type") == "image":
            content.append(ImageContent(data=block.get("data", ""), mime_type=block.get("mimeType", "")))
        else:
            content.append(TextContent(text=block.get("text", "")))
    script_result = {key: value for key, value in result.items() if key != "_meta"}
    details = {"server": server, "tool": tool}
    if limited.get("fullOutputPath"):
        details["fullOutputPath"] = limited["fullOutputPath"]
    return {
        "content": content,
        "details": details,
        "structuredContent": script_result,
        "isError": bool(result.get("isError")),
    }


# ---------------------------------------------------------------------------------------
# Tool definitions (port of extensions/mcp/tools.ts createMcpToolDefinition + resources.ts)
# ---------------------------------------------------------------------------------------


def _to_agent_tool_result(converted: dict):
    from ..agent_core.agent_loop import AgentToolResult

    return AgentToolResult(
        content=converted["content"],
        details=converted["details"],
        structured_content=converted["structuredContent"],
        is_error=converted["isError"] or None,
    )


def create_mcp_tool(connection: McpServerConnection, server: str, tool: dict, name: str, timeout_ms: int,
                    readable_resources) -> "AgentTool":
    """One MCP server tool as a tau tool: `mcp__<server>__<tool>`, labeled `server/tool`."""
    from ..agent_core.agent_loop import AgentTool

    tool_name = tool["name"]
    title = tool.get("title") or (tool.get("annotations") or {}).get("title")
    label = f"{server}/{tool_name}"
    description = (tool.get("description") or "").strip() or title or f"MCP tool {tool_name} from server {server}"

    def execute(tool_call_id, params, signal=None, on_update=None, ctx=None):
        def on_progress(progress):
            if on_update is None:
                return
            from ..ai.types import TextContent

            total = progress.get("total")
            text = progress.get("message") or f"Progress {progress.get('progress')}" + (f"/{total}" if total is not None else "")
            on_update({"content": [TextContent(text=text)], "details": {"server": server, "tool": tool_name}})

        result = connection.call_tool(
            tool_name,
            params or {},
            timeout_ms=timeout_ms,
            signal=signal,
            on_progress=on_progress,
        )
        converted = convert_mcp_result(server, tool_name, result, readable_resources=readable_resources())
        return _to_agent_tool_result(converted)

    return AgentTool(
        name=name,
        description=description,
        parameters=normalize_mcp_input_schema(tool.get("inputSchema") or {}),
        label=label,
        execute=execute,
    )


def _string_argument(params, key: str):
    value = (params or {}).get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string")
    return value.strip() or None


def _is_mcp_app_resource(item: dict) -> bool:
    import re

    uri = item.get("uri") or item.get("uriTemplate") or ""
    return uri.startswith("ui://") or bool(re.search(r";\s*profile\s*=\s*\"?mcp-app\"?", item.get("mimeType") or "", re.IGNORECASE))


def _listed(server: str, item: dict) -> dict:
    rest = {key: value for key, value in item.items() if key not in ("_meta", "icons")}
    return {"server": server, **rest}


_LIST_PARAMETERS = {
    "type": "object",
    "properties": {
        "server": {"type": "string", "description": "MCP server name. Omit to list every server with resources."},
        "cursor": {"type": "string", "description": "Opaque cursor from a previous call with the same server; omit for the first page."},
    },
    "additionalProperties": False,
}

_READ_PARAMETERS = {
    "type": "object",
    "properties": {
        "server": {"type": "string", "description": "MCP server name exactly as configured. Must match the 'server' field returned by list_mcp_resources."},
        "uri": {"type": "string", "description": "Resource URI to read. Must be one of the URIs returned by list_mcp_resources."},
    },
    "required": ["server", "uri"],
    "additionalProperties": False,
}


def create_resource_tools(servers_fn) -> list:
    """The three resource tools (port of extensions/mcp/resources.ts). `servers_fn` returns the
    connections whose resources they reach, at call time."""
    from ..agent_core.agent_loop import AgentTool
    from ..ai.types import TextContent

    def find_server(name: str):
        servers = servers_fn()
        server = next((candidate for candidate in servers if candidate.name == name), None)
        if server:
            return server
        available = ", ".join(candidate.name for candidate in servers)
        suffix = f". Servers with resources: {available}" if available else ""
        raise ValueError(f'MCP server "{name}" has no resources{suffix}')

    def json_result(tool: str, server_name, payload: dict):
        limited = limit_mcp_content([{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}], save_to_temp_file)
        content = [TextContent(text=block["text"]) for block in limited["content"] if block.get("type") == "text"]
        details = {"server": server_name or "", "tool": tool}
        if limited.get("fullOutputPath"):
            details["fullOutputPath"] = limited["fullOutputPath"]
        return _to_agent_tool_result({"content": content, "details": details, "structuredContent": payload, "isError": False})

    def make_list_tool(tool_name: str, description: str, key: str, page_method: str, all_method: str):
        def execute(tool_call_id, params, signal=None, on_update=None, ctx=None):
            server_name = _string_argument(params, "server")
            cursor = _string_argument(params, "cursor")
            servers = servers_fn()
            if server_name:
                server = find_server(server_name)
                result = getattr(server, page_method)(cursor, timeout_ms=server.timeout_ms)
                items = result.get(key) or []
                payload = {"server": server.name, key: [_listed(server.name, item) for item in items if not _is_mcp_app_resource(item)]}
                if result.get("nextCursor") is not None:
                    payload["nextCursor"] = result["nextCursor"]
                return json_result(tool_name, server_name, payload)
            if cursor:
                raise ValueError("cursor can only be used when a server is specified")
            items: list = []
            errors: list = []
            for server in sorted(servers, key=lambda candidate: candidate.name):
                try:
                    listed_items = getattr(server, all_method)(timeout_ms=server.timeout_ms)
                    items.extend(_listed(server.name, item) for item in listed_items if not _is_mcp_app_resource(item))
                except Exception as error:
                    errors.append({"server": server.name, "error": str(error)})
            payload = {key: items}
            if errors:
                payload["errors"] = errors
            return json_result(tool_name, server_name, payload)

        return AgentTool(
            name=tool_name,
            description=description,
            parameters=_LIST_PARAMETERS,
            label=tool_name,
            execute=execute,
        )

    def read_execute(tool_call_id, params, signal=None, on_update=None, ctx=None):
        server_name = _string_argument(params, "server")
        uri = _string_argument(params, "uri")
        if not server_name:
            raise ValueError("server must be provided")
        if not uri:
            raise ValueError("uri must be provided")
        server = find_server(server_name)
        result = server.read_resource(uri, timeout_ms=server.timeout_ms, signal=signal)
        contents = result.get("contents") or []
        blocks: list = []
        for content in contents:
            if len(contents) > 1:
                blocks.append({"type": "text", "text": f"{content.get('uri', '')}:"})
            blocks.append({"type": "resource", "resource": content})
        converted = to_mcp_model_content(server.name, {"content": blocks}, save_output=save_to_temp_file)
        limited = limit_mcp_content(
            converted if converted else [{"type": "text", "text": f"Resource {uri} is empty."}],
            save_to_temp_file,
        )
        content = []
        for block in limited["content"]:
            if block.get("type") == "image":
                from ..ai.types import ImageContent

                content.append(ImageContent(data=block.get("data", ""), mime_type=block.get("mimeType", "")))
            else:
                content.append(TextContent(text=block.get("text", "")))
        details = {"server": server.name, "tool": READ_MCP_RESOURCE_TOOL}
        if limited.get("fullOutputPath"):
            details["fullOutputPath"] = limited["fullOutputPath"]
        script_contents = [{key: value for key, value in item.items() if key != "_meta"} for item in contents]
        return _to_agent_tool_result(
            {
                "content": content,
                "details": details,
                "structuredContent": {"server": server.name, "uri": uri, "contents": script_contents},
                "isError": False,
            }
        )

    return [
        make_list_tool(
            LIST_MCP_RESOURCES_TOOL,
            "Lists resources provided by MCP servers. Resources allow servers to share data that provides context to language models, such as files, database schemas, or application-specific information. Prefer resources over web search when possible.",
            "resources",
            "resources_page",
            "all_resources",
        ),
        make_list_tool(
            LIST_MCP_RESOURCE_TEMPLATES_TOOL,
            "Lists resource templates provided by MCP servers. Parameterized resource templates allow servers to share data that takes parameters and provides context to language models, such as files, database schemas, or application-specific information. Prefer resource templates over web search when possible.",
            "resourceTemplates",
            "resource_templates_page",
            "all_resource_templates",
        ),
        AgentTool(
            name=READ_MCP_RESOURCE_TOOL,
            description="Read a specific resource from an MCP server given the server name and resource URI.",
            parameters=_READ_PARAMETERS,
            label=READ_MCP_RESOURCE_TOOL,
            execute=read_execute,
        ),
    ]


# ---------------------------------------------------------------------------------------
# Manager (port of extensions/mcp/index.ts, minus the TUI manager and OAuth)
# ---------------------------------------------------------------------------------------


class McpManager:
    """Connects the servers from `mcp.json` when a session starts and keeps their tools
    registered. `direct` tools are declared to the model on registration; `codemode` and
    `deferred` tools stay registered but undeclared, reachable through `tool_search`,
    which activates the matches."""

    def __init__(self, session, agent_dir: str, cwd: str, project_trusted: bool,
                 allow_tools: bool = True, notify=None):
        self.session = session
        self.cwd = cwd
        self.allow_tools = allow_tools
        self._notify = notify or (lambda message, level="info": None)
        self._lock = threading.Lock()
        self.servers: list = []
        self.config_errors: list = []
        self._tool_owners: dict = {}
        self._server_tools: dict = {}
        self._server_searchable: dict = {}
        self._definitions: dict = {}
        self._searchable: dict = {}
        self._resource_tools_registered = False
        self._resource_tools_exposure = None
        self._resource_tools_registered = False
        self._waited_for_startup = False
        self._closed = False

        loaded = load_mcp_config(agent_dir, cwd, project_trusted)
        self.config_errors = loaded.errors
        for entry in loaded.servers:
            self.servers.append(_ServerState(entry))
        if not self.servers and not self.config_errors:
            return
        for state in self.servers:
            if self._is_enabled(state):
                threading.Thread(target=self._start_connection, args=(state,), daemon=True).start()
        # Discovery is activated from the config, before servers connect, like the node build.
        self._ensure_tool_search()
        self._update_prompt_section()
    # -- state

    @staticmethod
    def _is_enabled(state) -> bool:
        return state.entry.config.get("enabled", True) is not False

    def find_server(self, name: str):
        return next((state for state in self.servers if state.entry.name == name), None)

    def wait_for_startup(self, timeout_ms: int = DEFAULT_STARTUP_WAIT_MS):
        """The first prompt waits for servers with `direct` tools, so they are declared in its
        first request, but not indefinitely. Servers whose tools are searched instead do not
        hold up the prompt."""
        if self._waited_for_startup or self._closed:
            return
        self._waited_for_startup = True
        deadline = time.monotonic() + timeout_ms / 1000
        for state in list(self.servers):
            if not self._is_enabled(state) or "direct" not in self._configured_exposures(state):
                continue
            while state.ready is not None and not state.ready.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._notify("MCP servers are still connecting; their tools become available once connected.")
                    return
                state.ready.wait(min(remaining, 0.2))
    def format_status(self) -> str:
        """Port of the `/mcp` plain status output."""

        if not self.servers and not self.config_errors:
            return f"No MCP servers configured. Add them to {os.path.realpath(get_agent_dir())}/mcp.json or .tau/mcp.json."
        lines = []
        for state in self.servers:
            name = state.entry.name
            connection = state.connection
            if not self._is_enabled(state):
                lines.append(f"{name}: disabled")
                continue
            if connection is None:
                lines.append(f"{name}: starting")
                continue
            if connection.state == "connected":
                tool_count = len(connection.tools)
                lines.append(f"{name}: connected, {tool_count} tool{'s' if tool_count != 1 else ''}")
            else:
                state_text = {"disconnected": "disconnected, reconnects on next call"}.get(connection.state, connection.state)
                lines.append(f"{name}: {state_text}")
                if connection.error and connection.state != "connected":
                    for error_line in connection.error.split("\n"):
                        lines.append(f"    {error_line}")
        for error in self.config_errors:
            lines.append(f"config error: {error}")
        return "\n".join(lines)

    # -- connections

    def _start_connection(self, state):
        try:
            connection = McpServerConnection(
                state.entry,
                self.cwd,
                on_tools=lambda conn: self._register_server_tools(conn),
                on_change=lambda conn: self._on_connection_change(conn),
            )
            state.connection = connection
            connection.get_client()
        except Exception:
            pass  # the failure shows in the connection state and in /mcp
        finally:
            if state.ready is not None:
                state.ready.set()

    def _on_connection_change(self, connection):
        if connection.state in ("failed", "disconnected") and connection.error:
            first_line = connection.error.split("\n", 1)[0]
            self._notify(f'MCP server "{connection.name}": {first_line}', "warning")

    # -- tool registration

    def _exposure_of(self, state) -> str:
        return state.entry.config.get("exposure") or "codemode"

    def _configured_exposures(self, state) -> set:
        exposures = {self._exposure_of(state)}
        exposures.update((state.entry.config.get("toolExposure") or {}).values())
        return exposures

    def _register_server_tools(self, connection: McpServerConnection):
        server = connection.name
        state = self.find_server(server)
        if state is None or not self._is_enabled(state):
            return
        current: set = set()
        # Like Codex, all tools whose names sanitize to the same name get the hash suffix, so
        # which one would keep the plain name does not depend on the order of the list.
        plain = []
        seen = set()
        for tool in connection.tools:
            if tool["name"] not in seen:
                seen.add(tool["name"])
                plain.append(create_mcp_tool_name(server, tool["name"]))

        def assign_name(tool_name: str, owner: str) -> str:
            def is_taken(candidate: str) -> bool:
                existing = self._tool_owners.get(candidate)
                return (
                    (existing is not None and existing != owner)
                    or candidate in current
                    or plain.count(candidate) != 1
                )

            name = create_mcp_tool_name(server, tool_name, is_taken)
            self._tool_owners[name] = owner
            current.add(name)
            return name

        readable_resources = lambda: any(
            candidate.connection is not None
            and candidate.connection.has_resources
            and self._is_enabled(candidate)
            and self._exposure_of(candidate) != "hidden"
            for candidate in self.servers
        )

        # A tool list refresh replaces the server's previous entries.
        with self._lock:
            for old_name in self._server_searchable.get(server, ()):
                self._searchable.pop(old_name, None)
        to_activate: list = []
        with self._lock:
            for tool in connection.tools:
                tool_name = tool["name"]
                exposure = get_mcp_tool_exposure(state.entry.config, tool_name)
                name = assign_name(tool_name, f"{server}\0{tool_name}")
                if exposure == "hidden":
                    continue
                input_schema = tool.get("inputSchema") or {}
                if exposure == "direct" and not is_mcp_input_schema_declarable(input_schema):
                    # Declared, an unrepresentable parameter name would make every request
                    # fail, and tool_search refuses to load it either; it stays unreachable.
                    self._notify(
                        f"{server}: {tool_name} is not declared (parameter names providers reject)",
                        "warning",
                    )
                    continue
                definition = create_mcp_tool(
                    connection, server, tool, name, connection.timeout_ms, readable_resources
                )
                self._definitions[name] = definition
                self.session.register_tool(definition)
                if exposure == "direct":
                    to_activate.append(name)
                else:
                    summary = mcp_server_summary(
                        state.entry.config.get("description"), connection.instructions
                    )
                    namespace_text = " ".join(
                        part for part in (mcp_namespace(server), summary, connection.instructions or "") if part
                    )
                    self._searchable[name] = {
                        "definition": definition,
                        "description": definition.description,
                        "inputSchema": input_schema,
                        "namespace_text": namespace_text,
                    }
            previous_searchable = self._server_searchable.get(server, set())
            self._server_searchable[server] = {
                name for name in current if name in self._searchable
            }
            stale = previous_searchable - self._server_searchable[server]
            for name in stale:
                self._searchable.pop(name, None)
        if to_activate and self.allow_tools:
            self.session.set_active_tools_by_name([*self.session.get_active_tool_names(), *to_activate])
        self._ensure_tool_search()
        self._sync_resource_tools()
        self._update_prompt_section()

    def _ensure_tool_search(self):
        """Register and activate `tool_search` once any enabled server has tools that are
        not declared, like the node build's ensureDiscoveryActive."""
        with self._lock:
            if TOOL_SEARCH_TOOL_NAME in self._definitions:
                return
            needed = any(
                self._is_enabled(state) and bool({"codemode", "deferred"} & self._configured_exposures(state))
                for state in self.servers
            )
            if not needed:
                return
            definition = create_tool_search_tool(self._search_and_load)
            self._definitions[TOOL_SEARCH_TOOL_NAME] = definition
        self.session.register_tool(definition, snippet=TOOL_SEARCH_PROMPT_SNIPPET)
        if self.allow_tools:
            active = self.session.get_active_tool_names()
            if TOOL_SEARCH_TOOL_NAME not in active:
                self.session.set_active_tools_by_name([*active, TOOL_SEARCH_TOOL_NAME])

    def _search_and_load(self, query: str, limit: int) -> list:
        """Rank the searchable tools that are not active yet and activate the matches, so the
        next model call declares them (port of tool-search's searchAndLoad)."""
        active = set(self.session.get_active_tool_names())
        with self._lock:
            searchable = dict(self._searchable)
        documents = []
        for name, info in searchable.items():
            if name in active:
                continue
            # A tool with parameter names providers reject could not be declared anyway.
            if not is_mcp_input_schema_declarable(info["inputSchema"]):
                continue
            documents.append(
                {
                    "name": name,
                    "text": tool_search_text({"description": info["description"], "inputSchema": info["inputSchema"]}),
                    "namespace_text": info["namespace_text"],
                }
            )
        matches = rank_documents(query, documents, limit)
        if matches:
            self.session.set_active_tools_by_name([*self.session.get_active_tool_names(), *matches])
        return [{"name": name, "description": searchable[name]["description"]} for name in matches]

    def _sync_resource_tools(self):
        """Register the resource tools with the widest exposure of the servers they reach,
        like the node build's syncResourceTools."""
        servers_with_resources = [
            state
            for state in self.servers
            if state.connection is not None
            and state.connection.has_resources
            and self._is_enabled(state)
            and self._exposure_of(state) != "hidden"
        ]
        with self._lock:
            if not servers_with_resources:
                return
            exposures = {self._exposure_of(state) for state in servers_with_resources}
            exposure = next(
                (candidate for candidate in ("direct", "codemode", "deferred") if candidate in exposures),
                "hidden",
            )
            if self._resource_tools_registered and self._resource_tools_exposure == exposure:
                return
            if self._resource_tools_registered:
                for name in RESOURCE_TOOL_NAMES:
                    self._searchable.pop(name, None)
                    self._definitions.pop(name, None)
            self._resource_tools_registered = True
            self._resource_tools_exposure = exposure
            definitions = create_resource_tools(
                lambda: [state.connection for state in servers_with_resources if state.connection]
            )
            for definition in definitions:
                self._definitions[definition.name] = definition
                self.session.register_tool(definition)
                if exposure != "direct":
                    self._searchable[definition.name] = {
                        "definition": definition,
                        "description": definition.description,
                        "inputSchema": definition.parameters,
                        "namespace_text": "",
                    }
        if exposure == "direct" and self.allow_tools:
            active = self.session.get_active_tool_names()
            names = [definition.name for definition in definitions if definition.name not in active]
            if names:
                self.session.set_active_tools_by_name([*active, *names])

    def _update_prompt_section(self):
        """The `mcp_servers` section lists the enabled servers whose tools are not declared,
        so the model knows they exist and can find them with tool_search."""
        if not self.allow_tools:
            # No tools are active, so tool_search never activates; listing servers would
            # advertise tools the model cannot reach.
            self.session._extra_prompt_sections.pop("mcp_servers", None)
            self.session._rebuild_system_prompt(self.session.get_active_tool_names())
            return
        listings = []
        for state in self.servers:
            if not self._is_enabled(state):
                continue
            if not ({"codemode", "deferred"} & self._configured_exposures(state)):
                continue
            instructions = state.connection.instructions if state.connection else None
            summary = mcp_server_summary(state.entry.config.get("description"), instructions)
            listings.append({"name": state.entry.name, "summary": summary})
        section = render_servers_section(listings)
        if section:
            self.session._extra_prompt_sections["mcp_servers"] = section
        else:
            self.session._extra_prompt_sections.pop("mcp_servers", None)
        self.session._rebuild_system_prompt(self.session.get_active_tool_names())
    def close(self):
        self._closed = True
        for state in self.servers:
            if state.connection:
                state.connection.close()


class _ServerState:
    def __init__(self, entry: McpServerEntry):
        self.entry = entry
        self.connection: Optional[McpServerConnection] = None
        self.ready = threading.Event()


