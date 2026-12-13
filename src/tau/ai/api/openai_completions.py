"""Port of tau-ai/src/api/openai-completions.ts.

Streaming chat completions over the OpenAI wire format, including the compat
resolution that adapts the request to each OpenAI-compatible server.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from typing import Optional

from .. import http_client
from ..error_body import format_provider_error, normalize_provider_error
from ..event_stream import AbortError, AbortSignal, AssistantMessageEventStream
from ..identity import get_identity_headers, merge_client_identity
from ..models import calculate_cost, clamp_thinking_level
from ..provider_retry import ProviderError, retry_provider_request
from ..sanitize_unicode import sanitize_surrogates
from ..simple_options import build_base_options, clamp_thinking_budget_to_answer_room, resolve_sampling_params, thinking_budget_for_level
from ..streaming_json import ToolCallArgumentsStream
from ..text import get_system_message_text, render_system_message_update
from ..transcript import (
    get_declared_tools,
    resolve_transcript,
    resolve_transcript_tools,
    to_tool_declaration,
)
from ..types import (
    AssistantMessage,
    ImageContent,
    Model,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    Usage,
    UsageCost,
    now_ms,
)
from .transform_messages import transform_messages

OPENAI_COMPLETIONS_REASONING_FIELDS = ["reasoning_content", "reasoning", "reasoning_text"]

DEFAULT_COMPAT = {
    "supportsStore": True,
    "supportsDeveloperRole": False,
    "supportsReasoningEffort": True,
    "supportsUsageInStreaming": True,
    "supportsFinishReason": True,
    "maxTokensField": "max_completion_tokens",
    "requiresToolResultName": False,
    "requiresAssistantAfterToolResult": False,
    "requiresNonNullAssistantContent": False,
    "requiresToolsWithToolHistory": False,
    "requiresThinkingAsText": False,
    "requiresReasoningContentOnAssistantMessages": False,
    "thinkingFormat": "openai",
    "openRouterRouting": {},
    "vercelGatewayRouting": {},
    "chatTemplateKwargs": {},
    "chatTemplateArgs": {},
    "zaiToolStream": False,
    "supportsThinkingTokenBudget": False,
    "thinkingTokenBudgetField": None,
    "supportsStrictMode": False,
    "supportsOpenAIGrammarTools": False,
    "supportsMidConvoSystemMessages": False,
    "supportsMidConvoToolAdditions": False,
    "cacheControlFormat": None,
    "sendSessionAffinityHeaders": False,
    "sessionAffinityFormat": "openai",
    "supportsLongCacheRetention": True,
    "promptCacheKeyMode": None,
    "vllmPriority": None,
}


def _has_header(headers, name: str) -> bool:
    if not headers:
        return False
    expected = name.lower()
    for key, value in headers.items():
        if key.lower() == expected and value is not None and str(value).strip():
            return True
    return False


def _get_client_api_key(provider: str, api_key, headers) -> str:
    if api_key:
        return api_key
    if _has_header(headers, "authorization") or _has_header(headers, "cf-aig-authorization"):
        return "unused"
    raise ValueError(f"No API key for provider: {provider}")


def _has_tool_history(messages) -> bool:
    for msg in messages:
        role = msg.role if not isinstance(msg, dict) else msg.get("role")
        if role == "toolResult":
            return True
        if role == "assistant":
            for block in msg.content:
                btype = block.type if not isinstance(block, dict) else block.get("type")
                if btype == "toolCall":
                    return True
    return False


def _block_type(block) -> str:
    return block.type if not isinstance(block, dict) else block.get("type")


def _block_get(block, snake_key: str, json_key: str, default=None):
    if isinstance(block, dict):
        return block.get(json_key, block.get(snake_key, default))
    return getattr(block, snake_key, default)


def detect_compat(model: Model) -> dict:
    """Port of detectCompat: auto-detect from provider name and baseUrl."""
    provider = model.provider
    base_url = model.base_url

    is_zai = provider in ("zai", "zai-coding-cn") or "api.z.ai" in base_url or "open.bigmodel.cn" in base_url
    is_together = provider == "together" or "api.together.ai" in base_url or "api.together.xyz" in base_url
    is_moonshot = provider in ("moonshotai", "moonshotai-cn") or "api.moonshot." in base_url
    is_open_router = provider == "openrouter" or "openrouter.ai" in base_url
    is_cloudflare_workers_ai = provider == "cloudflare-workers-ai" or "api.cloudflare.com" in base_url
    is_cloudflare_ai_gateway = provider == "cloudflare-ai-gateway" or "gateway.ai.cloudflare.com" in base_url
    is_nvidia = provider == "nvidia" or "integrate.api.nvidia.com" in base_url
    is_ant_ling = provider == "ant-ling" or "api.ant-ling.com" in base_url
    is_cerebras = provider == "cerebras" or "cerebras.ai" in base_url
    is_deepseek = provider == "deepseek" or "deepseek.com" in base_url.lower()

    is_non_standard = (
        is_nvidia
        or is_cerebras
        or provider == "xai"
        or "api.x.ai" in base_url
        or is_together
        or "chutes.ai" in base_url
        or is_deepseek
        or is_zai
        or is_moonshot
        or provider == "opencode"
        or "opencode.ai" in base_url
        or is_cloudflare_workers_ai
        or is_cloudflare_ai_gateway
        or is_ant_ling
    )

    use_max_tokens = (
        "chutes.ai" in base_url
        or is_deepseek
        or is_moonshot
        or is_cloudflare_ai_gateway
        or is_together
        or is_nvidia
        or is_ant_ling
        or is_zai
    )

    is_grok = provider == "xai" or "api.x.ai" in base_url
    is_open_ai = provider == "openai" or "api.openai.com" in base_url
    cache_control_format = "anthropic" if provider == "openrouter" and model.id.startswith("anthropic/") else None

    return {
        "supportsStore": not is_non_standard,
        "supportsDeveloperRole": is_open_ai,
        "supportsReasoningEffort": not (is_grok or is_zai or is_moonshot or is_together or is_cloudflare_ai_gateway or is_nvidia or is_ant_ling),
        "supportsUsageInStreaming": True,
        "supportsFinishReason": True,
        "maxTokensField": "max_tokens" if use_max_tokens else "max_completion_tokens",
        "requiresToolResultName": False,
        "requiresAssistantAfterToolResult": False,
        "requiresNonNullAssistantContent": False,
        "requiresToolsWithToolHistory": False,
        "requiresThinkingAsText": False,
        "requiresReasoningContentOnAssistantMessages": is_deepseek,
        "thinkingFormat": (
            "deepseek" if (is_deepseek or is_ant_ling)
            else "zai" if is_zai
            else "together" if is_together
            else "openrouter" if is_open_router
            else "openai"
        ),
        "openRouterRouting": {},
        "vercelGatewayRouting": {},
        "chatTemplateKwargs": {},
        "chatTemplateArgs": {},
        "zaiToolStream": False,
        "supportsThinkingTokenBudget": False,
        "thinkingTokenBudgetField": None,
        "supportsStrictMode": False,
        "supportsOpenAIGrammarTools": False,
        "supportsMidConvoSystemMessages": False,
        "supportsMidConvoToolAdditions": False,
        "cacheControlFormat": cache_control_format,
        "sendSessionAffinityHeaders": is_open_router,
        "sessionAffinityFormat": "openrouter" if is_open_router else "openai",
        "supportsLongCacheRetention": not (is_together or is_cloudflare_workers_ai or is_cloudflare_ai_gateway or is_nvidia or is_ant_ling),
    }


def get_compat(model: Model) -> dict:
    detected = detect_compat(model)
    if not model.compat:
        return dict(detected)
    resolved = dict(detected)
    for key in detected:
        if key in model.compat and model.compat[key] is not None:
            resolved[key] = model.compat[key]
    if model.compat.get("thinkingFormat") == "ant-ling":
        resolved["thinkingFormat"] = "deepseek"
    for optional in ("cacheControlFormat", "promptCacheKeyMode", "vllmPriority"):
        if optional in model.compat:
            resolved[optional] = model.compat[optional]
    return resolved


def _short_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalize_tool_call_id(model: Model, id: str) -> str:
    if "|" in id:
        separator_index = id.index("|")
        call_id = re.sub(r"[^a-zA-Z0-9_-]", "_", id[:separator_index])
        item_id = re.sub(r"[^a-zA-Z0-9_-]", "_", id[separator_index + 1:])
        combined_id = f"{call_id}_{item_id}" if item_id else call_id
        if len(combined_id) <= 40:
            return combined_id
        hash_ = _short_hash(id)[:8]
        prefix = call_id[: max(1, 40 - len(hash_) - 1)]
        return f"{prefix}_{hash_}"
    if model.provider == "openai":
        return id[:40] if len(id) > 40 else id
    return id


def convert_tools(tools: list, compat: dict) -> list:
    result = []
    for tool in tools:
        name = tool["name"] if isinstance(tool, dict) else tool.name
        description = tool["description"] if isinstance(tool, dict) else tool.description
        parameters = tool["parameters"] if isinstance(tool, dict) else tool.parameters
        function = {
            "name": name,
            "description": description,
            "parameters": json.loads(json.dumps(parameters)),
        }
        if compat.get("supportsStrictMode", False) is not False:
            function["strict"] = False
        result.append({"type": "function", "function": function})
    return result


def convert_messages(model: Model, context: dict, compat: dict) -> list:
    """Port of convertMessages: transcript messages -> OpenAI chat completion params."""
    normalized_context = resolve_transcript(context, compat.get("supportsMidConvoSystemMessages"))
    params: list = []

    transformed_messages = transform_messages(
        normalized_context["messages"], model, lambda id: _normalize_tool_call_id(model, id)
    )
    transcript_tools = resolve_transcript_tools(
        normalized_context["messages"],
        "additions"
        if compat.get("supportsMidConvoSystemMessages") is True and compat.get("supportsMidConvoToolAdditions") is True
        else "none",
    )
    instruction_role = "developer" if (model.reasoning and compat.get("supportsDeveloperRole")) else "system"

    last_role = None
    system_index = 0

    i = 0
    while i < len(transformed_messages):
        msg = transformed_messages[i]
        role = msg.role if not isinstance(msg, dict) else msg.get("role")

        if compat.get("requiresAssistantAfterToolResult") and last_role == "toolResult" and role == "user":
            params.append({"role": "assistant", "content": "I have processed the tool results."})

        if role == "system":
            added_tools = []
            if system_index >= transcript_tools["foldedSystemMessages"]:
                added_tools = _block_get(msg, "tools_added", "toolsAdded") or []
            system_index += 1
            if added_tools:
                params.append({"role": "system", "tools": convert_tools(added_tools, compat)})
            if i == 0:
                from ..text import get_system_message_text as gsm

                text = gsm(msg)
            else:
                from ..text import render_system_message_update as rsmu

                text = rsmu(msg)
            if len(text) > 0:
                params.append({"role": instruction_role, "content": sanitize_surrogates(text)})
        elif role == "user":
            content = msg.content if not isinstance(msg, dict) else msg.get("content")
            if isinstance(content, str):
                params.append({"role": "user", "content": sanitize_surrogates(content)})
            else:
                parts = []
                for item in content:
                    itype = _block_type(item)
                    if itype == "text":
                        text = _block_get(item, "text", "text")
                        if len(text) == 0:
                            continue
                        parts.append({"type": "text", "text": sanitize_surrogates(text)})
                    else:
                        parts.append(
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": f"data:{_block_get(item, 'mime_type', 'mimeType')};base64,{_block_get(item, 'data', 'data')}"
                                },
                            }
                        )
                if len(parts) == 0:
                    i += 1
                    continue
                params.append({"role": "user", "content": parts})
        elif role == "assistant":
            requires_empty = compat.get("requiresAssistantAfterToolResult") or compat.get("requiresNonNullAssistantContent")
            assistant_msg = {"role": "assistant", "content": "" if requires_empty else None}

            msg_content = msg.content if not isinstance(msg, dict) else msg.get("content", [])
            text_blocks = [b for b in msg_content if _block_type(b) == "text"]
            text_parts = []
            for block in text_blocks:
                text = _block_get(block, "text", "text")
                if text.strip():
                    text_parts.append({"type": "text", "text": sanitize_surrogates(text)})
            assistant_text = "".join(part["text"] for part in text_parts)

            thinking_blocks = [b for b in msg_content if _block_type(b) == "thinking"]
            tool_calls = [b for b in msg_content if _block_type(b) == "toolCall"]

            non_empty_thinking = [b for b in thinking_blocks if _block_get(b, "thinking", "thinking").strip()]
            if non_empty_thinking:
                if compat.get("requiresThinkingAsText"):
                    thinking_text = "\n\n".join(sanitize_surrogates(_block_get(b, "thinking", "thinking")) for b in non_empty_thinking)
                    assistant_msg["content"] = [{"type": "text", "text": thinking_text}, *text_parts]
                else:
                    if len(assistant_text) > 0:
                        assistant_msg["content"] = assistant_text
                    field = _block_get(non_empty_thinking[0], "thinking_signature", "thinkingSignature")
                    if field not in OPENAI_COMPLETIONS_REASONING_FIELDS:
                        # Sessions written before signatures existed carry none; an
                        # openai-format reasoning model still accepts the replay.
                        if model.reasoning and compat.get("thinkingFormat") == "openai":
                            field = "reasoning_content"
                        else:
                            field = None
                    if field in OPENAI_COMPLETIONS_REASONING_FIELDS:
                        assistant_msg[field] = "\n".join(_block_get(b, "thinking", "thinking") for b in non_empty_thinking)
            elif len(assistant_text) > 0:
                assistant_msg["content"] = assistant_text

            if tool_calls:
                assistant_msg["tool_calls"] = [
                    {
                        "id": _block_get(tc, "id", "id"),
                        "type": "function",
                        "function": {
                            "name": _block_get(tc, "name", "name"),
                            "arguments": json.dumps(_block_get(tc, "arguments", "arguments") or {}),
                        },
                    }
                    for tc in tool_calls
                ]
            if (
                compat.get("requiresReasoningContentOnAssistantMessages")
                and model.reasoning
                and "reasoning_content" not in assistant_msg
            ):
                assistant_msg["reasoning_content"] = ""
            content = assistant_msg["content"]
            has_content = content is not None and (len(content) > 0 if isinstance(content, str) else len(content) > 0)
            if not has_content and "tool_calls" not in assistant_msg:
                i += 1
                continue
            params.append(assistant_msg)
        elif role == "toolResult":
            image_blocks = []
            j = i
            while j < len(transformed_messages):
                tool_msg = transformed_messages[j]
                tool_role = tool_msg.role if not isinstance(tool_msg, dict) else tool_msg.get("role")
                if tool_role != "toolResult":
                    break
                tool_msg_content = tool_msg.content if not isinstance(tool_msg, dict) else tool_msg.get("content", [])
                text_result = "\n".join(
                    _block_get(b, "text", "text") for b in tool_msg_content if _block_type(b) == "text"
                )
                has_images = any(_block_type(c) == "image" for c in tool_msg_content)
                has_text = len(text_result.strip()) > 0
                tool_result_text = text_result if has_text else ("(see attached image)" if has_images else "(no tool output)")
                tool_result_msg = {
                    "role": "tool",
                    "content": sanitize_surrogates(tool_result_text),
                    "tool_call_id": _block_get(tool_msg, "tool_call_id", "toolCallId"),
                }
                if compat.get("requiresToolResultName"):
                    tool_name = _block_get(tool_msg, "tool_name", "toolName")
                    if tool_name:
                        tool_result_msg["name"] = tool_name
                params.append(tool_result_msg)

                if has_images and "image" in (model.input or []):
                    for block in tool_msg_content:
                        if _block_type(block) == "image":
                            image_blocks.append(
                                {
                                    "type": "image_url",
                                    "image_url": {
                                        "url": f"data:{_block_get(block, 'mime_type', 'mimeType')};base64,{_block_get(block, 'data', 'data')}"
                                    },
                                }
                            )
                j += 1

            i = j - 1

            if image_blocks:
                if compat.get("requiresAssistantAfterToolResult"):
                    params.append({"role": "assistant", "content": "I have processed the tool results."})
                params.append(
                    {
                        "role": "user",
                        "content": [{"type": "text", "text": "Attached image(s) from tool result:"}, *image_blocks],
                    }
                )
                last_role = "user"
            else:
                last_role = "toolResult"
            i += 1
            continue

        last_role = role
        i += 1

    return params


def _parse_chunk_usage(raw_usage: dict, model: Model) -> Usage:
    prompt_tokens = raw_usage.get("prompt_tokens") or 0
    details = raw_usage.get("prompt_tokens_details") or {}
    cache_read_tokens = (
        details.get("cached_tokens")
        if details.get("cached_tokens") is not None
        else raw_usage.get("prompt_cache_hit_tokens")
        if raw_usage.get("prompt_cache_hit_tokens") is not None
        else raw_usage.get("cached_tokens") or 0
    )
    cache_write_tokens = details.get("cache_write_tokens") or 0
    input_tokens = max(0, prompt_tokens - cache_read_tokens - cache_write_tokens)
    output_tokens = raw_usage.get("completion_tokens") or 0
    completion_details = raw_usage.get("completion_tokens_details") or {}
    usage = Usage(
        input=input_tokens,
        output=output_tokens,
        cache_read=cache_read_tokens,
        cache_write=cache_write_tokens,
        reasoning=completion_details.get("reasoning_tokens") or raw_usage.get("reasoning_tokens") or 0,
        total_tokens=input_tokens + output_tokens + cache_read_tokens + cache_write_tokens,
        cost=UsageCost(),
    )
    calculate_cost(model, usage)
    return usage


def _map_stop_reason(reason):
    if reason is None:
        return {"stopReason": "stop"}
    if reason in ("stop", "end"):
        return {"stopReason": "stop"}
    if reason == "length":
        return {"stopReason": "length"}
    if reason in ("function_call", "tool_calls"):
        return {"stopReason": "toolUse"}
    if reason == "content_filter":
        return {"stopReason": "error", "errorMessage": "Provider finish_reason: content_filter"}
    if reason == "network_error":
        return {"stopReason": "error", "errorMessage": "Provider finish_reason: network_error"}
    return {"stopReason": "error", "errorMessage": f"Provider finish_reason: {reason}"}


def _build_chat_template_values(model, options, values, thinking_budget=None):
    resolved_values = {}
    for key, value in (values or {}).items():
        resolved = _resolve_chat_template_kwarg_value(model, options, value, thinking_budget)
        if resolved is not None:
            resolved_values[key] = resolved
    return resolved_values or None


def _resolve_chat_template_kwarg_value(model, options, value, thinking_budget=None):
    if not isinstance(value, dict):
        return value
    reasoning_effort = (options or {}).get("reasoningEffort") or (options or {}).get("reasoning_effort")
    if not reasoning_effort and value.get("omitWhenOff"):
        return None
    if value.get("$var") == "thinking.enabled":
        return bool(reasoning_effort)
    if value.get("$var") == "thinking.budget":
        return thinking_budget
    thinking_map = model.thinking_level_map or {}
    mapped = thinking_map.get(reasoning_effort) if reasoning_effort else thinking_map.get("off")
    if mapped is None and (not reasoning_effort and "off" not in thinking_map):
        return reasoning_effort
    return mapped if isinstance(mapped, str) else None


def build_params(model: Model, context: dict, options: Optional[dict] = None, compat: Optional[dict] = None) -> dict:
    options = options or {}
    compat = compat or get_compat(model)
    transcript_tools = resolve_transcript_tools(
        context["messages"],
        "additions"
        if compat.get("supportsMidConvoSystemMessages") is True and compat.get("supportsMidConvoToolAdditions") is True
        else "none",
    )
    messages = convert_messages(model, context, compat)

    params: dict = {
        "model": model.id,
        "messages": messages,
        "stream": True,
    }

    if compat.get("supportsUsageInStreaming", True) is not False:
        params["stream_options"] = {"include_usage": True}
    if compat.get("supportsStore"):
        params["store"] = False

    max_tokens = options.get("maxTokens", options.get("max_tokens"))
    if max_tokens:
        if compat.get("maxTokensField") == "max_tokens":
            params["max_tokens"] = max_tokens
        else:
            params["max_completion_tokens"] = max_tokens

    if options.get("temperature") is not None:
        params["temperature"] = options["temperature"]

    if transcript_tools["requestTools"]:
        params["tools"] = convert_tools(transcript_tools["requestTools"], compat)
        if compat.get("zaiToolStream"):
            params["tool_stream"] = True
    elif compat.get("requiresToolsWithToolHistory") and _has_tool_history(context["messages"]):
        params["tools"] = []

    tool_choice = options.get("toolChoice", options.get("tool_choice"))
    if tool_choice:
        params["tool_choice"] = tool_choice

    thinking_format = compat.get("thinkingFormat")
    reasoning_effort = options.get("reasoningEffort", options.get("reasoning_effort"))

    if thinking_format == "openai" and model.reasoning:
        if reasoning_effort and compat.get("supportsReasoningEffort"):
            mapped = (model.thinking_level_map or {}).get(reasoning_effort)
            params["reasoning_effort"] = mapped if isinstance(mapped, str) else reasoning_effort
        elif not reasoning_effort and compat.get("supportsReasoningEffort"):
            off_value = (model.thinking_level_map or {}).get("off")
            if isinstance(off_value, str):
                params["reasoning_effort"] = off_value
    elif model.reasoning and compat.get("supportsReasoningEffort"):
        # Other formats (zai/qwen/deepseek/...) are not used by this setup; keep the
        # openai-style fallback so behavior matches for compat-less models.
        if reasoning_effort:
            mapped = (model.thinking_level_map or {}).get(reasoning_effort)
            params["reasoning_effort"] = mapped if isinstance(mapped, str) else reasoning_effort

    sampling_params = resolve_sampling_params(model, reasoning_effort or "off", options.get("samplingParams") or options.get("sampling_params"))
    if sampling_params:
        params.update(sampling_params)

    return params


def stream(model: Model, context: dict, options: Optional[dict] = None) -> AssistantMessageEventStream:
    """Port of `stream`: returns the event stream immediately; the request runs in a thread."""
    stream_out = AssistantMessageEventStream()
    normalized_context = resolve_transcript(context, get_compat(model).get("supportsMidConvoSystemMessages"))

    def run():
        output = AssistantMessage(
            content=[],
            api=model.api,
            provider=model.provider,
            model=model.id,
            usage=Usage(cost=UsageCost()),
            stop_reason="pending",
            timestamp=now_ms(),
        )
        try:
            api_key = _get_client_api_key(
                model.provider,
                (options or {}).get("apiKey") or (options or {}).get("api_key"),
                (options or {}).get("headers"),
            )
            compat = get_compat(model)
            params = build_params(model, normalized_context, options, compat)

            on_payload = (options or {}).get("onPayload")
            if on_payload:
                next_params = on_payload(params, model)
                if next_params is not None:
                    params = next_params

            headers = get_identity_headers({"provider": model.provider, "baseUrl": model.base_url}, (options or {}).get("identity"))
            if model.headers:
                headers.update(model.headers)
            option_headers = (options or {}).get("headers")
            if option_headers:
                headers.update({k: v for k, v in option_headers.items() if v is not None})

            signal = (options or {}).get("signal")
            url = model.base_url.rstrip("/") + "/chat/completions"
            progress = (options or {}).get("onProgress")

            def do_request():
                if progress is not None:
                    progress.request_started()
                request = http_client.StreamedRequest(
                    url, headers, params, signal=signal,
                    timeout_ms=(options or {}).get("timeoutMs") or (options or {}).get("timeout_ms"),
                    on_upload=progress.upload_bytes if progress is not None else None,
                    on_receive=progress.receive_bytes if progress is not None else None,
                )
                request.open()
                return request

            streamed = retry_provider_request(
                do_request,
                max_retries=(options or {}).get("maxRetries") or (options or {}).get("max_retries"),
                max_retry_delay_ms=(options or {}).get("maxRetryDelayMs") or (options or {}).get("max_retry_delay_ms"),
                signal=signal,
                on_error_response=lambda resp: (options or {}).get("onResponse") and (options or {}).get("onResponse")(resp, model),
            )
            status, resp_headers = streamed.status_and_headers()
            if progress is not None:
                progress.headers_received()
            on_response = (options or {}).get("onResponse")
            if on_response:
                on_response({"status": status, "headers": resp_headers}, model)

            stream_out.push({"type": "start", "partial": output})

            text_block = None
            thinking_block = None
            has_finish_reason = False
            tool_call_blocks_by_index: dict[int, ToolCall] = {}
            tool_call_blocks_by_id: dict[str, ToolCall] = {}
            tool_call_states: dict[int, dict] = {}
            blocks = output.content

            def get_content_index(block) -> int:
                return blocks.index(block)

            def finish_block(block):
                content_index = get_content_index(block)
                if content_index == -1:
                    return
                if block.type == "text":
                    stream_out.push({"type": "text_end", "contentIndex": content_index, "content": block.text, "partial": output})
                elif block.type == "thinking":
                    stream_out.push({"type": "thinking_end", "contentIndex": content_index, "content": block.thinking, "partial": output})
                elif block.type == "toolCall":
                    state = tool_call_states.pop(getattr(block, "_stream_id", id(block)), None)
                    if state is not None:
                        result = state["arguments"].finish()
                        block.arguments = result["arguments"]
                        if result.get("argumentsError"):
                            block.arguments_error = result["argumentsError"]
                    stream_out.push({"type": "toolcall_end", "contentIndex": content_index, "toolCall": block, "partial": output})

            def ensure_text_block():
                nonlocal text_block
                if text_block is None:
                    text_block = TextContent(text="")
                    blocks.append(text_block)
                    stream_out.push({"type": "text_start", "contentIndex": get_content_index(text_block), "partial": output})
                return text_block

            def ensure_thinking_block():
                nonlocal thinking_block
                if thinking_block is None:
                    thinking_block = ThinkingContent(thinking="")
                    blocks.append(thinking_block)
                    stream_out.push({"type": "thinking_start", "contentIndex": get_content_index(thinking_block), "partial": output})
                return thinking_block

            def ensure_tool_call_block(tool_call_delta: dict):
                stream_index = tool_call_delta.get("index") if isinstance(tool_call_delta.get("index"), int) else None
                function = tool_call_delta.get("function") or {}
                name = function.get("name") or ""
                block = tool_call_blocks_by_index.get(stream_index) if stream_index is not None else None
                if block is None and tool_call_delta.get("id"):
                    block = tool_call_blocks_by_id.get(tool_call_delta["id"])
                if block is None:
                    block = ToolCall(id=tool_call_delta.get("id") or "", name=name, arguments={})
                    state = {"stream_index": stream_index, "arguments": ToolCallArgumentsStream()}
                    tool_call_states[id(block)] = state
                    if stream_index is not None:
                        tool_call_blocks_by_index[stream_index] = block
                    if tool_call_delta.get("id"):
                        tool_call_blocks_by_id[tool_call_delta["id"]] = block
                    blocks.append(block)
                    stream_out.push({"type": "toolcall_start", "contentIndex": get_content_index(block), "partial": output})
                state = tool_call_states[id(block)]
                if stream_index is not None and state["stream_index"] is None:
                    state["stream_index"] = stream_index
                    tool_call_blocks_by_index[stream_index] = block
                if tool_call_delta.get("id"):
                    tool_call_blocks_by_id[tool_call_delta["id"]] = block
                if not block.name and name:
                    block.name = name
                return block, state

            for sse_event in streamed.events():
                data = sse_event.data
                if not data or data == "[DONE]":
                    continue
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if not isinstance(chunk, dict):
                    continue

                chunk_id = chunk.get("id")
                if chunk_id and not output.response_id:
                    output.response_id = chunk_id
                chunk_model = chunk.get("model")
                if isinstance(chunk_model, str) and chunk_model and chunk_model != model.id:
                    if not output.response_model:
                        output.response_model = chunk_model
                if chunk.get("usage"):
                    output.usage = _parse_chunk_usage(chunk["usage"], model)

                choices = chunk.get("choices")
                choice = choices[0] if isinstance(choices, list) and choices else None
                if choice is None:
                    continue

                if not chunk.get("usage") and choice.get("usage"):
                    output.usage = _parse_chunk_usage(choice["usage"], model)

                finish_reason = choice.get("finish_reason")
                if finish_reason:
                    output.raw_stop_reason = finish_reason
                    mapped = _map_stop_reason(finish_reason)
                    output.stop_reason = mapped["stopReason"]
                    if mapped.get("errorMessage"):
                        output.error_message = mapped["errorMessage"]
                    has_finish_reason = True

                delta = choice.get("delta")
                if delta:
                    found_reasoning_field = None
                    for field in OPENAI_COMPLETIONS_REASONING_FIELDS:
                        value = delta.get(field)
                        if isinstance(value, str) and len(value) > 0:
                            found_reasoning_field = field
                            break
                    if found_reasoning_field:
                        reasoning_delta = delta[found_reasoning_field]
                        if isinstance(reasoning_delta, str) and len(reasoning_delta) > 0:
                            block = ensure_thinking_block()
                            if block.thinking_signature is None:
                                block.thinking_signature = found_reasoning_field
                            block.thinking += reasoning_delta
                            if progress is not None:
                                progress.content_delta(len(reasoning_delta))
                            stream_out.push(
                                {
                                    "type": "thinking_delta",
                                    "contentIndex": get_content_index(block),
                                    "delta": reasoning_delta,
                                    "partial": output,
                                }
                            )

                    content = delta.get("content")
                    if content is not None and len(content) > 0:
                        block = ensure_text_block()
                        block.text += content
                        if progress is not None:
                            progress.content_delta(len(content))
                        stream_out.push(
                            {
                                "type": "text_delta",
                                "contentIndex": get_content_index(block),
                                "delta": content,
                                "partial": output,
                            }
                        )

                    tool_calls = delta.get("tool_calls")
                    if tool_calls:
                        for tool_call_delta in tool_calls:
                            block, state = ensure_tool_call_block(tool_call_delta)
                            if not block.id and tool_call_delta.get("id"):
                                block.id = tool_call_delta["id"]
                                tool_call_blocks_by_id[tool_call_delta["id"]] = block
                            function = tool_call_delta.get("function") or {}
                            name = function.get("name")
                            if not block.name and name:
                                block.name = name
                            arguments_text = function.get("arguments")
                            delta_text = ""
                            if arguments_text:
                                delta_text = arguments_text
                                block.arguments = state["arguments"].append(arguments_text)
                                if progress is not None:
                                    progress.content_delta(len(arguments_text))
                            stream_out.push(
                                {
                                    "type": "toolcall_delta",
                                    "contentIndex": get_content_index(block),
                                    "delta": delta_text,
                                    "partial": output,
                                }
                            )

            for block in list(blocks):
                finish_block(block)

            if signal is not None and signal.aborted:
                raise RuntimeError("Request was aborted")
            if output.stop_reason == "aborted":
                raise RuntimeError("Request was aborted")
            if not has_finish_reason and not compat.get("supportsFinishReason", True):
                output.stop_reason = "toolUse" if any(_block_type(b) == "toolCall" for b in output.content) else "stop"
            if output.stop_reason == "error":
                raise RuntimeError(output.error_message or "Provider returned an error stop reason")
            if (compat.get("supportsFinishReason", True) and not has_finish_reason) or output.stop_reason == "pending":
                raise RuntimeError("Stream ended without finish_reason")

            stream_out.push({"type": "done", "reason": output.stop_reason, "message": output})
            stream_out.end()
        except BaseException as error:
            output.stop_reason = "aborted" if _is_abort(error, (options or {}).get("signal")) else "error"
            norm = normalize_provider_error(error)
            output.error_message = format_provider_error(norm)
            stream_out.push({"type": "error", "reason": output.stop_reason, "error": output})
            stream_out.end()

    def _is_abort(error, signal) -> bool:
        return isinstance(error, AbortError) or (signal is not None and signal.aborted)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return stream_out


def stream_simple(model: Model, context: dict, options: Optional[dict] = None) -> AssistantMessageEventStream:
    """Port of `streamSimple`: builds base options, clamps the thinking level, delegates."""
    options = options or {}
    _get_client_api_key(model.provider, options.get("apiKey") or options.get("api_key"), options.get("headers"))
    base = build_base_options(model, context, options, options.get("apiKey") or options.get("api_key"))
    base["toolChoice"] = options.get("toolChoice")
    clamped_reasoning = clamp_thinking_level(model, options["reasoning"]) if options.get("reasoning") else None
    reasoning_effort = None if clamped_reasoning == "off" else clamped_reasoning
    merged = dict(base)
    merged["reasoningEffort"] = reasoning_effort
    if options.get("thinkingBudgets"):
        merged["thinkingBudgets"] = options["thinkingBudgets"]
    if options.get("onProgress") is not None:
        merged["onProgress"] = options["onProgress"]
    return stream(model, context, merged)