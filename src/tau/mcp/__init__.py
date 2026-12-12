"""Port of @duangle/tau-mcp: the MCP client, transports, and shared helpers.

Thread-based port of the async TypeScript original: requests block the calling
thread and are settled from transport reader threads. The experimental
stateless protocol revision (2026-07-28), subscriptions, sampling, and
elicitation are not ported; the classic initialize handshake is.
"""

from .client import McpClient, McpInitializeRejectedError
from .config import is_mcp_server_override, validate_mcp_server_config
from .input_schema import is_mcp_input_schema_declarable, normalize_mcp_input_schema
from .jsonrpc import (
    JSON_RPC_ERROR_CODES,
    McpAbortError,
    McpConnectionClosedError,
    McpError,
    McpTimeoutError,
    parse_json_rpc_message,
)
from .model_content import to_mcp_model_content
from .naming import create_mcp_tool_name, mcp_namespace, mcp_server_summary
from .output_limit import MCP_OUTPUT_MAX_BYTES, limit_mcp_content
from .transports import StdioTransport, StreamableHttpTransport

__all__ = [
    "JSON_RPC_ERROR_CODES",
    "MCP_OUTPUT_MAX_BYTES",
    "McpAbortError",
    "McpClient",
    "McpConnectionClosedError",
    "McpError",
    "McpInitializeRejectedError",
    "McpTimeoutError",
    "StdioTransport",
    "StreamableHttpTransport",
    "create_mcp_tool_name",
    "is_mcp_input_schema_declarable",
    "is_mcp_server_override",
    "limit_mcp_content",
    "mcp_namespace",
    "mcp_server_summary",
    "normalize_mcp_input_schema",
    "parse_json_rpc_message",
    "to_mcp_model_content",
    "validate_mcp_server_config",
]