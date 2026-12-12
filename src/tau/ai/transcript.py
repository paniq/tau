"""Port of tau-ai/src/utils/transcript.ts: system-message replay and tool state."""

from __future__ import annotations

import copy
import json
from typing import Optional

from .text import content_text, get_system_message_text


def create_initial_system_message(system_prompt: Optional[str], tools):
    has_system_prompt = system_prompt is not None and len(system_prompt) > 0
    has_tools = tools is not None and len(tools) > 0
    if not has_system_prompt and not has_tools:
        return None
    msg = {"role": "system", "content": system_prompt or "", "timestamp": 0}
    if has_tools:
        msg["toolsAdded"] = tools
    return msg


def normalize_context(context: dict) -> dict:
    """Fold systemPrompt/tools shorthand into a leading system message.

    `context` is a dict with optional "systemPrompt", "messages", "tools".
    Returns {"messages": [...]}.
    """
    initial = create_initial_system_message(context.get("systemPrompt"), context.get("tools"))
    messages = context.get("messages") or []
    if initial is not None:
        messages = [initial, *messages]
    return {"messages": messages}


def _msg_get(message, snake_key: str, json_key: str, default=None):
    if isinstance(message, dict):
        return message.get(json_key, message.get(snake_key, default))
    return getattr(message, snake_key, default)


def _tools_added(message):
    return _msg_get(message, "tools_added", "toolsAdded") or []


def _tools_removed(message):
    return _msg_get(message, "tools_removed", "toolsRemoved") or []


def _tool_name(tool):
    return tool["name"] if isinstance(tool, dict) else tool.name
def _is_system(message) -> bool:
    role = message.get("role") if isinstance(message, dict) else message.role
    return role == "system"

def get_initial_system_message(messages):
    first = messages[0] if messages else None
    return first if first is not None and _is_system(first) else None


def get_current_tools(messages) -> list:
    tools: dict[str, any] = {}
    for message in messages:
        if not _is_system(message):
            continue
        for tool in _tools_removed(message):
            tools.pop(_tool_name(tool), None)
        for tool in _tools_added(message):
            tools[_tool_name(tool)] = tool
    return list(tools.values())


def get_current_system_message(messages):
    content: list[str] = []
    sections: dict[str, str] = {}
    timestamp = None
    for message in messages:
        if not _is_system(message):
            continue
        if timestamp is None:
            timestamp = _msg_get(message, "timestamp", "timestamp")
        text = content_text(_msg_get(message, "content", "content") or "")
        if len(text) > 0:
            content.append(text)
        for name, value in (_msg_get(message, "sections", "sections") or {}).items():
            if value is None:
                sections.pop(name, None)
            else:
                sections[name] = value
    tools = get_current_tools(messages)
    if timestamp is None and not tools:
        return None
    msg = {"role": "system", "content": "\n\n".join(content), "timestamp": timestamp if timestamp is not None else 0}
    if sections:
        msg["sections"] = dict(sections)
    if tools:
        msg["toolsAdded"] = tools
    return msg


def get_current_system_prompt(messages) -> str:
    message = get_current_system_message(messages)
    if message is None:
        return ""
    return get_system_message_text(message)


def collapse_system_messages(context: dict) -> dict:
    head = get_current_system_message(context["messages"])
    messages = [m for m in context["messages"] if not _is_system(m)]
    return {"messages": [head, *messages] if head else messages}


def resolve_transcript(context: dict, supports_mid_convo_system_messages):
    return context if supports_mid_convo_system_messages else collapse_system_messages(context)


def to_tool_declaration(tool) -> dict:
    """Strip executable/display fields and JSON round-trip the schema (matches TS behavior)."""
    if isinstance(tool, dict):
        name, description, parameters = tool["name"], tool["description"], tool["parameters"]
        constrained = tool.get("constrainedSampling")
    else:
        name, description, parameters = tool.name, tool.description, tool.parameters
        constrained = getattr(tool, "constrained_sampling", None)
    decl = {
        "name": name,
        "description": description,
        "parameters": json.loads(json.dumps(parameters)),
    }
    if constrained is not None:
        decl["constrainedSampling"] = constrained
    return decl


def declarations_equal(left, right) -> bool:
    return json.dumps(to_tool_declaration(left), sort_keys=False) == json.dumps(
        to_tool_declaration(right), sort_keys=False
    )


def get_tool_state_changes(previous: list, current: list) -> dict:
    previous_tools = {to_tool_declaration(t)["name"]: t for t in previous}
    current_tools = {to_tool_declaration(t)["name"]: t for t in current}
    tools_added = [
        to_tool_declaration(tool)
        for tool in current
        if to_tool_declaration(tool)["name"] not in previous_tools
        or not declarations_equal(previous_tools[to_tool_declaration(tool)["name"]], tool)
    ]
    tools_removed = [
        {"name": tool["name"] if isinstance(tool, dict) else tool.name}
        for tool in previous
        if to_tool_declaration(tool)["name"] not in current_tools
        or not declarations_equal(tool, current_tools[to_tool_declaration(tool)["name"]])
    ]
    return {"toolsAdded": tools_added, "toolsRemoved": tools_removed}


def get_declared_tools(messages) -> list:
    definitions: dict[str, any] = {}
    for message in messages:
        if not _is_system(message):
            continue
        for tool in _tools_added(message):
            definitions[_tool_name(tool)] = tool
    return list(definitions.values())


def _find_last_non_additive_tool_change(system_messages) -> int:
    declared: set[str] = set()
    last = -1
    for index, message in enumerate(system_messages):
        removed = _tools_removed(message)
        if len(removed) > 0:
            last = index
        for tool in _tools_added(message):
            name = _tool_name(tool)
            if name in declared:
                last = index
            declared.add(name)
    return last


def has_non_additive_tool_changes(messages) -> bool:
    return _find_last_non_additive_tool_change([m for m in messages if _is_system(m)]) >= 0


def resolve_transcript_tools(messages, support: str) -> dict:
    system_messages = [m for m in messages if _is_system(m)]
    if support == "none":
        return {
            "requestTools": get_current_tools(system_messages),
            "foldedSystemMessages": len(system_messages),
        }
    if support == "changes":
        return {"requestTools": [], "foldedSystemMessages": 0}
    folded = max(
        (1 if get_initial_system_message(messages) else 0),
        _find_last_non_additive_tool_change(system_messages) + 1,
    )
    return {
        "requestTools": get_current_tools(system_messages[:folded]),
        "foldedSystemMessages": folded,
    }