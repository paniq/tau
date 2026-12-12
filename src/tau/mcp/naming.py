"""Port of tau-mcp/src/naming.ts."""

from __future__ import annotations

import hashlib
import re

# Provider tool names are limited to 64 characters of [A-Za-z0-9_-].
MAX_TOOL_NAME_LENGTH = 64

_NON_IDENTIFIER = re.compile(r"[^A-Za-z0-9_]")


def create_mcp_tool_name(server: str, tool: str, is_taken=None) -> str:
    """`mcp__<server>__<tool>`, sanitized and shortened with a hash suffix when too long."""
    name = _NON_IDENTIFIER.sub("_", f"mcp__{server}__{tool}")
    if is_taken is None:
        is_taken = lambda candidate: False
    if len(name) <= MAX_TOOL_NAME_LENGTH and not is_taken(name):
        return name
    digest = hashlib.sha256(f"{server}\0{tool}".encode("utf-8")).hexdigest()[:8]
    return f"{name[: MAX_TOOL_NAME_LENGTH - len(digest) - 1]}_{digest}"


def mcp_namespace(server: str) -> str:
    """Namespace of a server's tools: `mcp__<server>` with `-` replaced by `_`."""
    return f"mcp__{server.replace('-', '_')}"


def mcp_server_summary(description, instructions) -> str:
    """A server's one-line summary: the first line of its configured `description`, else of the
    instructions it sent in `initialize`. Heading lines ending in `:` are skipped when a line
    follows."""
    source = (description or "").strip() or (instructions or "").strip()
    lines = [line.strip() for line in source.split("\n")]
    for line in lines:
        if line and not line.endswith(":"):
            return line
    return lines[0] if lines else ""