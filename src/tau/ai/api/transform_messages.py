"""Port of tau-ai/src/api/transform-messages.ts.

Normalizes messages for cross-provider replay: drops foreign thinking blocks,
normalizes tool call IDs, downgrades unsupported images, and synthesizes empty
tool results for orphaned tool calls.
"""

from __future__ import annotations

import time

from ..types import (
    AssistantMessage,
    ImageContent,
    TextContent,
    ToolCall,
    ToolResultMessage,
)

NON_VISION_USER_IMAGE_PLACEHOLDER = "(image omitted: model does not support images)"
NON_VISION_TOOL_IMAGE_PLACEHOLDER = "(tool image omitted: model does not support images)"
ERROR_TOOL_IMAGE_PLACEHOLDER = "(image attached after the tool results)"


def _block_type(block):
    return block["type"] if isinstance(block, dict) else block.type


def _replace_images_with_placeholder(content, placeholder: str) -> list:
    result = []
    previous_was_placeholder = False
    for block in content:
        if _block_type(block) == "image":
            if not previous_was_placeholder:
                result.append(TextContent(text=placeholder))
            previous_was_placeholder = True
            continue
        result.append(block)
        text = block["text"] if isinstance(block, dict) else getattr(block, "text", None)
        previous_was_placeholder = text == placeholder
    return result


def _content_of(msg):
    """Messages reach this module both as dataclasses and as plain dicts (anything read
    back from a session file is a dict), so every field access goes through here."""
    return msg.content if not isinstance(msg, dict) else msg.get("content")


def _copy_of(msg) -> dict:
    return dict(msg.__dict__) if not isinstance(msg, dict) else dict(msg)


def _downgrade_unsupported_images(messages, model) -> list:
    if "image" in (model.input or []):
        return messages
    result = []
    for msg in messages:
        role = msg.role if not isinstance(msg, dict) else msg.get("role")
        content = _content_of(msg)
        if role == "user" and isinstance(content, list):
            new = _copy_of(msg)
            new["content"] = _replace_images_with_placeholder(content, NON_VISION_USER_IMAGE_PLACEHOLDER)
            result.append(new)
        elif role == "toolResult":
            new = _copy_of(msg)
            new["content"] = _replace_images_with_placeholder(content, NON_VISION_TOOL_IMAGE_PLACEHOLDER)
            result.append(new)
        else:
            result.append(msg)
    return result


def transform_messages(messages, model, normalize_tool_call_id=None) -> list:
    tool_call_id_map: dict[str, str] = {}
    normalized = []
    for msg in messages:
        content = msg.content if not isinstance(msg, dict) else msg.get("content")
        if content is None:
            copy = dict(msg.__dict__) if not isinstance(msg, dict) else dict(msg)
            copy["content"] = []
            normalized.append(copy)
        else:
            normalized.append(msg)
    image_aware = _downgrade_unsupported_images(normalized, model)

    transformed = []
    for msg in image_aware:
        role = msg.role if not isinstance(msg, dict) else msg.get("role")
        if role in ("system", "user"):
            transformed.append(msg)
            continue
        if role == "toolResult":
            normalized_id = tool_call_id_map.get(msg.tool_call_id if not isinstance(msg, dict) else msg.get("toolCallId"))
            if normalized_id:
                tool_call_id = msg.tool_call_id if not isinstance(msg, dict) else msg.get("toolCallId")
                if normalized_id != tool_call_id:
                    copy = dict(msg.__dict__) if not isinstance(msg, dict) else dict(msg)
                    key = "tool_call_id" if not isinstance(msg, dict) else "toolCallId"
                    copy[key] = normalized_id
                    transformed.append(copy)
                    continue
            transformed.append(msg)
            continue
        if role == "assistant":
            provider = msg.provider if not isinstance(msg, dict) else msg.get("provider")
            api = msg.api if not isinstance(msg, dict) else msg.get("api")
            model_id = msg.model if not isinstance(msg, dict) else msg.get("model")
            is_same_model = provider == model.provider and api == model.api and model_id == model.id

            transformed_content = []
            msg_content = msg.content if not isinstance(msg, dict) else msg.get("content", [])
            for block in msg_content:
                btype = _block_type(block)
                if btype == "thinking":
                    if not is_same_model:
                        continue
                    redacted = block.redacted if not isinstance(block, dict) else block.get("redacted")
                    signature = block.thinking_signature if not isinstance(block, dict) else block.get("thinkingSignature")
                    if redacted or signature:
                        transformed_content.append(block)
                        continue
                    thinking = block.thinking if not isinstance(block, dict) else block.get("thinking", "")
                    if not thinking or thinking.strip() == "":
                        continue
                    transformed_content.append(block)
                elif btype == "text":
                    if is_same_model:
                        transformed_content.append(block)
                    else:
                        text = block.text if not isinstance(block, dict) else block.get("text")
                        transformed_content.append(TextContent(text=text))
                elif btype == "toolCall":
                    tool_call = block
                    if not is_same_model:
                        thought_signature = (
                            tool_call.thought_signature if not isinstance(tool_call, dict) else tool_call.get("thoughtSignature")
                        )
                        if thought_signature:
                            copy = dict(tool_call.__dict__) if not isinstance(tool_call, dict) else dict(tool_call)
                            key = "thought_signature" if not isinstance(tool_call, dict) else "thoughtSignature"
                            copy[key] = None
                            tool_call = copy
                    if not is_same_model and normalize_tool_call_id is not None:
                        tool_call_id = tool_call.id if not isinstance(tool_call, dict) else tool_call.get("id")
                        normalized_id = normalize_tool_call_id(tool_call_id)
                        if normalized_id != tool_call_id:
                            tool_call_id_map[tool_call_id] = normalized_id
                            copy = dict(tool_call.__dict__) if not isinstance(tool_call, dict) else dict(tool_call)
                            key = "id" if not isinstance(tool_call, dict) else "id"
                            copy[key] = normalized_id
                            tool_call = copy
                    transformed_content.append(tool_call)
                else:
                    transformed_content.append(block)

            copy = dict(msg.__dict__) if not isinstance(msg, dict) else dict(msg)
            copy["content"] = transformed_content
            transformed.append(copy)
        else:
            transformed.append(msg)

    # Second pass: insert synthetic empty tool results for orphaned tool calls.
    result = []
    pending_tool_calls: list = []
    existing_tool_result_ids: set = set()
    held_system_messages: list = []

    def close_pending():
        nonlocal pending_tool_calls, existing_tool_result_ids
        if pending_tool_calls:
            for tc in pending_tool_calls:
                tc_id = tc.id if not isinstance(tc, dict) else tc.get("id")
                tc_name = tc.name if not isinstance(tc, dict) else tc.get("name")
                if tc_id not in existing_tool_result_ids:
                    result.append(
                        ToolResultMessage(
                            tool_call_id=tc_id,
                            tool_name=tc_name,
                            content=[TextContent(text="No result provided")],
                            is_error=True,
                            timestamp=int(time.time() * 1000),
                        )
                    )
            pending_tool_calls = []
            existing_tool_result_ids = set()
        result.extend(held_system_messages)
        held_system_messages.clear()

    for msg in transformed:
        role = msg.role if not isinstance(msg, dict) else msg.get("role")
        if role == "assistant":
            close_pending()
            stop_reason = msg.stop_reason if not isinstance(msg, dict) else msg.get("stopReason")
            if stop_reason in ("error", "aborted"):
                continue
            msg_content = msg.content if not isinstance(msg, dict) else msg.get("content", [])
            tool_calls = [b for b in msg_content if _block_type(b) == "toolCall"]
            if tool_calls:
                pending_tool_calls = tool_calls
                existing_tool_result_ids = set()
            result.append(msg)
        elif role == "toolResult":
            tool_call_id = msg.tool_call_id if not isinstance(msg, dict) else msg.get("toolCallId")
            existing_tool_result_ids.add(tool_call_id)
            result.append(msg)
        elif role == "system":
            if pending_tool_calls:
                held_system_messages.append(msg)
            else:
                result.append(msg)
        elif role == "user":
            close_pending()
            result.append(msg)
        else:
            result.append(msg)

    close_pending()
    return result