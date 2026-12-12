"""Port of tau-ai/src/utils/estimate.ts: context token estimation."""

from __future__ import annotations

import json
import math
from typing import Optional

CHARS_PER_TOKEN = 3.5
ESTIMATED_IMAGE_CHARS = 4800


def calculate_context_tokens(usage) -> int:
    if isinstance(usage, dict):
        total = usage.get("totalTokens", 0)
        return total or (
            usage.get("input", 0) + usage.get("output", 0) + usage.get("cacheRead", 0) + usage.get("cacheWrite", 0)
        )
    return usage.total_tokens or (usage.input + usage.output + usage.cache_read + usage.cache_write)


def _safe_json_stringify(value) -> str:
    try:
        return json.dumps(value)
    except Exception:
        return "[unserializable]"


def _estimate_text_and_image_content_chars(content) -> int:
    if isinstance(content, str):
        return len(content)
    chars = 0
    for block in content:
        btype = block["type"] if isinstance(block, dict) else block.type
        if btype == "text":
            chars += len(block["text"] if isinstance(block, dict) else block.text)
        else:
            chars += ESTIMATED_IMAGE_CHARS
    return chars


def estimate_text_tokens(text: str) -> int:
    return math.ceil(len(text) / CHARS_PER_TOKEN)


def estimate_text_and_image_content_tokens(content) -> int:
    return math.ceil(_estimate_text_and_image_content_chars(content) / CHARS_PER_TOKEN)


def estimate_message_tokens(message) -> int:
    role = message.role if not isinstance(message, dict) else message.get("role")
    if role == "system":
        from .text import get_system_message_text

        def _added(m):
            return m.get("toolsAdded") if isinstance(m, dict) else m.tools_added

        def _removed(m):
            return m.get("toolsRemoved") if isinstance(m, dict) else m.tools_removed

        return (
            estimate_text_tokens(get_system_message_text(message))
            + estimate_tools_tokens(_added(message))
            + estimate_tools_tokens(_removed(message))
        )
    if role == "user":
        content = message.content if not isinstance(message, dict) else message.get("content")
        return estimate_text_and_image_content_tokens(content)
    if role == "toolResult":
        content = message.content if not isinstance(message, dict) else message.get("content")
        return estimate_text_and_image_content_tokens(content)

    chars = 0
    content = message.content if not isinstance(message, dict) else message.get("content", [])
    for block in content:
        btype = block["type"] if isinstance(block, dict) else block.type
        if btype == "text":
            chars += len(block["text"] if isinstance(block, dict) else block.text)
        elif btype == "thinking":
            chars += len(block["thinking"] if isinstance(block, dict) else block.thinking)
        else:
            name = block["name"] if isinstance(block, dict) else block.name
            arguments = block["arguments"] if isinstance(block, dict) else block.arguments
            chars += len(name) + len(_safe_json_stringify(arguments))
    return math.ceil(chars / CHARS_PER_TOKEN)


def _get_last_assistant_usage_info(messages):
    latest_prefix_timestamp = float("-inf")
    usage_info = None
    for i, message in enumerate(messages):
        role = message.role if not isinstance(message, dict) else message.get("role")
        if role == "assistant":
            timestamp = message.timestamp if not isinstance(message, dict) else message.get("timestamp", 0)
            stop_reason = message.stop_reason if not isinstance(message, dict) else message.get("stopReason")
            usage = message.usage if not isinstance(message, dict) else message.get("usage")
            usage_applies_to_prefix = timestamp >= latest_prefix_timestamp
            if usage is not None and (
                usage_applies_to_prefix
                and stop_reason not in ("aborted", "error")
                and calculate_context_tokens(usage) > 0
            ):
                usage_info = {"usage": usage, "index": i}
        timestamp = message.timestamp if not isinstance(message, dict) else message.get("timestamp", 0)
        latest_prefix_timestamp = max(latest_prefix_timestamp, timestamp)
    return usage_info


def estimate_context_tokens(context) -> dict:
    messages = context["messages"] if isinstance(context, dict) and "messages" in context else context
    usage_info = _get_last_assistant_usage_info(messages)
    if usage_info:
        usage_tokens = calculate_context_tokens(usage_info["usage"])
        trailing_tokens = 0
        for i in range(usage_info["index"] + 1, len(messages)):
            trailing_tokens += estimate_message_tokens(messages[i])
        return {
            "tokens": usage_tokens + trailing_tokens,
            "usageTokens": usage_tokens,
            "trailingTokens": trailing_tokens,
            "lastUsageIndex": usage_info["index"],
        }
    tokens = 0
    for message in messages:
        tokens += estimate_message_tokens(message)
    return {"tokens": tokens, "usageTokens": 0, "trailingTokens": tokens, "lastUsageIndex": None}


def estimate_tools_tokens(tools) -> int:
    if not tools:
        return 0
    return estimate_text_tokens(_safe_json_stringify(tools))