"""Port of tau-mcp/src/input-schema.ts."""

from __future__ import annotations

import re

PROPERTY_NAME = re.compile(r"^[a-zA-Z0-9_.-]{1,64}$")

_DATA_KEYWORDS = ("const", "enum", "default", "examples")


def normalize_mcp_input_schema(schema: dict) -> dict:
    """The tool's input schema as an object schema: parameters must be objects, MCP servers may
    omit `type`, and some providers reject object schemas without `properties`."""
    return {
        **schema,
        "type": schema.get("type") or "object",
        **({} if "properties" in schema else {"properties": {}}),
    }


def is_mcp_input_schema_declarable(schema) -> bool:
    """Whether every property name in the input schema, at any depth, is one LLM tool APIs
    accept. A tool with another name (`$vectorSearch`, `StartTime<`) cannot be declared to the
    model."""
    if isinstance(schema, list):
        return all(is_mcp_input_schema_declarable(item) for item in schema)
    if not isinstance(schema, dict):
        return True
    for key, value in schema.items():
        if key == "properties" and isinstance(value, dict):
            for name, property_schema in value.items():
                if not PROPERTY_NAME.match(name) or not is_mcp_input_schema_declarable(property_schema):
                    return False
        elif key in _DATA_KEYWORDS:
            continue
        elif not is_mcp_input_schema_declarable(value):
            return False
    return True