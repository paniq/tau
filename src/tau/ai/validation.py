"""Port of tau-ai/src/utils/validation.ts: tool argument validation."""

from __future__ import annotations

import copy
import json

from .schema_validate import compile_validator

_validator_cache: dict[int, object] = {}


def _get_validator(schema):
    key = id(schema)
    cached = _validator_cache.get(key)
    if cached is not None:
        return cached
    validator = compile_validator(schema, coerce=True, unresolved_refs="reject")
    _validator_cache[key] = validator
    return validator


def _format_validation_path(pointer: str) -> str:
    if pointer == "":
        return "root"
    return ".".join(
        segment.replace("~1", "/").replace("~0", "~") for segment in pointer[1:].split("/")
    )


def validate_tool_call(tools: list, tool_call) -> dict:
    name = tool_call["name"] if isinstance(tool_call, dict) else tool_call.name
    tool = next((t for t in tools if (t["name"] if isinstance(t, dict) else t.name) == name), None)
    if tool is None:
        raise ValueError(f'Tool "{name}" not found')
    return validate_tool_arguments(tool, tool_call)


def validate_tool_arguments(tool, tool_call) -> dict:
    """Validated (and potentially coerced) arguments; raises ValueError with the model-facing message."""
    tc_name = tool["name"] if isinstance(tool, dict) else tool.name
    arguments_error = tool_call.get("argumentsError") if isinstance(tool_call, dict) else getattr(tool_call, "arguments_error", None)
    raw_arguments = tool_call.get("arguments") if isinstance(tool_call, dict) else getattr(tool_call, "arguments", None)
    if arguments_error:
        raise ValueError(f'Invalid arguments for tool "{tc_name}": {arguments_error}')
    parameters = tool["parameters"] if isinstance(tool, dict) else tool.parameters
    validator = _get_validator(parameters)
    result = validator.parse(copy.deepcopy(raw_arguments if raw_arguments is not None else {}))
    if result.ok:
        return result.value
    errors = "\n".join(f"  - {_format_validation_path(e.path)}: {e.message}" for e in result.errors)
    received = json.dumps(raw_arguments, indent=2)
    raise ValueError(
        f'Validation failed for tool "{tc_name}":\n{errors}\n\nReceived arguments:\n{received}'
    )