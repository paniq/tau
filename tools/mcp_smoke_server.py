"""Minimal stdio MCP server for smoke-testing the port's client (no dependencies).

Speaks newline-delimited JSON-RPC: initialize, tools/list (one text tool, one image-less
echo tool, one paginated list via nextCursor), tools/call, resources/list, resources/read,
notifications/initialized.
"""

import json
import sys

TOOLS = [
    {
        "name": "echo",
        "description": "Echoes the message back.",
        "inputSchema": {"type": "object", "properties": {"message": {"type": "string"}}, "required": ["message"]},
    },
    {
        "name": "big_output",
        "description": "Returns a large text output.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "fail",
        "description": "Always returns an error result.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]

RESOURCES = [
    {"uri": "test://note", "name": "note", "mimeType": "text/plain", "description": "A test note"},
]


def send(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def main():
    initialized = False
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        method = message.get("method")
        request_id = message.get("id")
        if method == "initialize":
            send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {"tools": {"listChanged": False}, "resources": {}},
                        "serverInfo": {"name": "smoke-test-server", "version": "1.0.0"},
                        "instructions": "Smoke test server.\nSecond line.",
                    },
                }
            )
        elif method == "notifications/initialized":
            initialized = True
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            params = message.get("params") or {}
            name = params.get("name")
            args = params.get("arguments") or {}
            if name == "echo":
                send(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {"content": [{"type": "text", "text": f"echo: {args.get('message', '')}"}]},
                    }
                )
            elif name == "big_output":
                text = "\n".join(f"line {i}" for i in range(5000))
                send({"jsonrpc": "2.0", "id": request_id, "result": {"content": [{"type": "text", "text": text}]}})
            elif name == "fail":
                send(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {"content": [{"type": "text", "text": "boom"}], "isError": True},
                    }
                )
            else:
                send(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32602, "message": f"Unknown tool: {name}"},
                    }
                )
        elif method == "resources/list":
            send({"jsonrpc": "2.0", "id": request_id, "result": {"resources": RESOURCES}})
        elif method == "resources/read":
            uri = (message.get("params") or {}).get("uri")
            if uri == "test://note":
                send(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {"contents": [{"uri": uri, "mimeType": "text/plain", "text": "hello from resource"}]},
                    }
                )
            else:
                send({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "not found"}})
        elif method == "ping":
            send({"jsonrpc": "2.0", "id": request_id, "result": {}})
        elif request_id is not None:
            send({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": f"Method not found: {method}"}})


if __name__ == "__main__":
    main()