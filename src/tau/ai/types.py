"""Core type definitions, ported from tau-ai/src/types.ts and providers/model-schema.ts.

Messages are plain dataclasses. `to_dict()` strips unset fields so serialized JSON
matches the original exactly (TypeScript `JSON.stringify` omits `undefined`).
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import Any, Optional, Union


def _strip_none(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None}


# ---------------------------------------------------------------- content blocks


@dataclass
class TextContent:
    type: str = "text"
    text: str = ""
    text_signature: Optional[str] = None

    def to_dict(self) -> dict:
        return _strip_none({"type": self.type, "text": self.text, "textSignature": self.text_signature})


@dataclass
class ThinkingContent:
    type: str = "thinking"
    thinking: str = ""
    thinking_signature: Optional[str] = None
    redacted: Optional[bool] = None

    def to_dict(self) -> dict:
        return _strip_none(
            {
                "type": self.type,
                "thinking": self.thinking,
                "thinkingSignature": self.thinking_signature,
                "redacted": self.redacted,
            }
        )


@dataclass
class ImageContent:
    type: str = "image"
    data: str = ""  # base64
    mime_type: str = ""

    def to_dict(self) -> dict:
        return {"type": self.type, "data": self.data, "mimeType": self.mime_type}


@dataclass
class ToolCall:
    type: str = "toolCall"
    id: str = ""
    name: str = ""
    arguments: dict = field(default_factory=dict)
    thought_signature: Optional[str] = None
    namespace: Optional[str] = None
    arguments_error: Optional[str] = None

    def to_dict(self) -> dict:
        return _strip_none(
            {
                "type": self.type,
                "id": self.id,
                "name": self.name,
                "arguments": self.arguments,
                "thoughtSignature": self.thought_signature,
                "namespace": self.namespace,
                "argumentsError": self.arguments_error,
            }
        )


ContentBlock = Union[TextContent, ThinkingContent, ImageContent, ToolCall]


def content_block_from_dict(d: dict) -> ContentBlock:
    t = d.get("type")
    if t == "text":
        return TextContent(text=d.get("text", ""), text_signature=d.get("textSignature"))
    if t == "thinking":
        return ThinkingContent(
            thinking=d.get("thinking", ""),
            thinking_signature=d.get("thinkingSignature"),
            redacted=d.get("redacted"),
        )
    if t == "image":
        return ImageContent(data=d.get("data", ""), mime_type=d.get("mimeType", ""))
    if t == "toolCall":
        return ToolCall(
            id=d.get("id", ""),
            name=d.get("name", ""),
            arguments=d.get("arguments") or {},
            thought_signature=d.get("thoughtSignature"),
            namespace=d.get("namespace"),
            arguments_error=d.get("argumentsError"),
        )
    raise ValueError(f"unknown content block type: {t}")


# ---------------------------------------------------------------- usage


@dataclass
class UsageCost:
    input: float = 0.0
    output: float = 0.0
    cache_read: float = 0.0
    cache_write: float = 0.0
    total: float = 0.0
    total_from_provider: Optional[bool] = None

    def to_dict(self) -> dict:
        return _strip_none(
            {
                "input": self.input,
                "output": self.output,
                "cacheRead": self.cache_read,
                "cacheWrite": self.cache_write,
                "total": self.total,
                "totalFromProvider": self.total_from_provider,
            }
        )


@dataclass
class Usage:
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    cache_write_1h: Optional[int] = None
    reasoning: Optional[int] = None
    image_output: Optional[int] = None
    total_tokens: int = 0
    cost: UsageCost = field(default_factory=UsageCost)

    def to_dict(self) -> dict:
        return _strip_none(
            {
                "input": self.input,
                "output": self.output,
                "cacheRead": self.cache_read,
                "cacheWrite": self.cache_write,
                "cacheWrite1h": self.cache_write_1h,
                "reasoning": self.reasoning,
                "imageOutput": self.image_output,
                "totalTokens": self.total_tokens,
                "cost": self.cost.to_dict(),
            }
        )

    @staticmethod
    def from_dict(d: dict) -> "Usage":
        cost = d.get("cost") or {}
        return Usage(
            input=d.get("input", 0),
            output=d.get("output", 0),
            cache_read=d.get("cacheRead", 0),
            cache_write=d.get("cacheWrite", 0),
            cache_write_1h=d.get("cacheWrite1h"),
            reasoning=d.get("reasoning"),
            image_output=d.get("imageOutput"),
            total_tokens=d.get("totalTokens", 0),
            cost=UsageCost(
                input=cost.get("input", 0.0),
                output=cost.get("output", 0.0),
                cache_read=cost.get("cacheRead", 0.0),
                cache_write=cost.get("cacheWrite", 0.0),
                total=cost.get("total", 0.0),
                total_from_provider=cost.get("totalFromProvider"),
            ),
        )


# ---------------------------------------------------------------- messages


@dataclass
class SystemMessage:
    role: str = "system"
    content: Union[str, list] = ""  # str | TextContent[]
    sections: Optional[dict] = None
    tools_added: Optional[list] = None  # Tool[]
    tools_removed: Optional[list] = None  # [{name}]
    timestamp: int = 0

    def to_dict(self) -> dict:
        return _strip_none(
            {
                "role": self.role,
                "content": self.content,
                "sections": self.sections,
                "toolsAdded": self.tools_added,
                "toolsRemoved": self.tools_removed,
                "timestamp": self.timestamp,
            }
        )


@dataclass
class UserMessage:
    role: str = "user"
    content: Union[str, list] = ""
    timestamp: int = 0

    def to_dict(self) -> dict:
        return {"role": self.role, "content": self.content, "timestamp": self.timestamp}


@dataclass
class AssistantMessage:
    role: str = "assistant"
    content: list = field(default_factory=list)
    api: str = ""
    provider: str = ""
    model: str = ""
    response_model: Optional[str] = None
    response_id: Optional[str] = None
    provider_thinking_level: Optional[str] = None
    thinking_level: Optional[str] = None
    diagnostics: Optional[list] = None
    usage: Usage = field(default_factory=Usage)
    stop_reason: str = "pending"
    error_message: Optional[str] = None
    raw_stop_reason: Optional[str] = None
    end_turn: Optional[bool] = None
    timestamp: int = 0
    duration_ms: Optional[int] = None

    def to_dict(self) -> dict:
        return _strip_none(
            {
                "role": self.role,
                "content": [c.to_dict() if hasattr(c, "to_dict") else c for c in self.content],
                "api": self.api,
                "provider": self.provider,
                "model": self.model,
                "responseModel": self.response_model,
                "responseId": self.response_id,
                "providerThinkingLevel": self.provider_thinking_level,
                "thinkingLevel": self.thinking_level,
                "diagnostics": self.diagnostics,
                "usage": self.usage.to_dict(),
                "stopReason": self.stop_reason,
                "errorMessage": self.error_message,
                "rawStopReason": self.raw_stop_reason,
                "endTurn": self.end_turn,
                "timestamp": self.timestamp,
                "durationMs": self.duration_ms,
            }
        )


@dataclass
class NestedToolCallRecord:
    id: str
    name: str
    status: str  # ok | error | unfinished
    arguments: Optional[dict] = None
    arguments_bytes: Optional[int] = None
    duration_ms: Optional[int] = None
    error: Optional[str] = None

    def to_dict(self) -> dict:
        return _strip_none(
            {
                "id": self.id,
                "name": self.name,
                "arguments": self.arguments,
                "argumentsBytes": self.arguments_bytes,
                "status": self.status,
                "durationMs": self.duration_ms,
                "error": self.error,
            }
        )


@dataclass
class NestedToolCalls:
    calls: list = field(default_factory=list)
    complete: bool = True

    def to_dict(self) -> dict:
        return {"calls": [c.to_dict() for c in self.calls], "complete": self.complete}


@dataclass
class ToolResultMessage:
    role: str = "toolResult"
    tool_call_id: str = ""
    tool_name: str = ""
    content: list = field(default_factory=list)
    details: Any = None
    usage: Optional[Usage] = None
    nested_calls: Optional[NestedToolCalls] = None
    is_error: bool = False
    timestamp: int = 0
    duration_ms: Optional[int] = None

    def to_dict(self) -> dict:
        return _strip_none(
            {
                "role": self.role,
                "toolCallId": self.tool_call_id,
                "toolName": self.tool_name,
                "content": [c.to_dict() if hasattr(c, "to_dict") else c for c in self.content],
                "details": self.details,
                "usage": self.usage.to_dict() if self.usage is not None else None,
                "nestedCalls": self.nested_calls.to_dict() if self.nested_calls is not None else None,
                "isError": self.is_error,
                "timestamp": self.timestamp,
                "durationMs": self.duration_ms,
            }
        )


Message = Union[SystemMessage, UserMessage, AssistantMessage, ToolResultMessage]


def message_from_dict(d: dict) -> Message:
    role = d.get("role")
    if role == "system":
        return SystemMessage(
            content=d.get("content", ""),
            sections=d.get("sections"),
            tools_added=d.get("toolsAdded"),
            tools_removed=d.get("toolsRemoved"),
            timestamp=d.get("timestamp", 0),
        )
    if role == "user":
        return UserMessage(content=d.get("content", ""), timestamp=d.get("timestamp", 0))
    if role == "assistant":
        usage = d.get("usage")
        return AssistantMessage(
            content=[content_block_from_dict(b) for b in (d.get("content") or [])],
            api=d.get("api", ""),
            provider=d.get("provider", ""),
            model=d.get("model", ""),
            response_model=d.get("responseModel"),
            response_id=d.get("responseId"),
            provider_thinking_level=d.get("providerThinkingLevel"),
            thinking_level=d.get("thinkingLevel"),
            diagnostics=d.get("diagnostics"),
            usage=Usage.from_dict(usage) if usage else Usage(),
            stop_reason=d.get("stopReason", "pending"),
            error_message=d.get("errorMessage"),
            raw_stop_reason=d.get("rawStopReason"),
            end_turn=d.get("endTurn"),
            timestamp=d.get("timestamp", 0),
            duration_ms=d.get("durationMs"),
        )
    if role == "toolResult":
        usage = d.get("usage")
        nested = d.get("nestedCalls")
        return ToolResultMessage(
            tool_call_id=d.get("toolCallId", ""),
            tool_name=d.get("toolName", ""),
            content=[content_block_from_dict(b) for b in (d.get("content") or [])],
            details=d.get("details"),
            usage=Usage.from_dict(usage) if usage else None,
            nested_calls=NestedToolCalls(
                calls=[NestedToolCallRecord(**c) for c in (nested or {}).get("calls", [])]
            )
            if nested
            else None,
            is_error=d.get("isError", False),
            timestamp=d.get("timestamp", 0),
            duration_ms=d.get("durationMs"),
        )
    raise ValueError(f"unknown message role: {role}")


# ---------------------------------------------------------------- tools and models


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    constrained_sampling: Optional[Any] = None

    def to_dict(self) -> dict:
        return _strip_none(
            {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
                "constrainedSampling": self.constrained_sampling,
            }
        )


@dataclass
class Model:
    id: str
    name: str
    api: str
    provider: str
    base_url: str
    input: list = field(default_factory=lambda: ["text"])
    input_limits: Optional[dict] = None
    cost: dict = field(default_factory=dict)
    headers: Optional[dict] = None
    rank: Optional[int] = None
    label: Optional[str] = None
    # chat model fields
    type: Optional[str] = None  # None means "chat"
    reasoning: bool = False
    thinking_level_map: Optional[dict] = None
    prompt_cache: Optional[dict] = None
    context_window: int = 0
    max_tokens: int = 0
    sampling_params: Optional[dict] = None
    sampling_params_by_thinking_level: Optional[dict] = None
    compat: Optional[dict] = None

    def to_dict(self) -> dict:
        return _strip_none(
            {
                "id": self.id,
                "name": self.name,
                "api": self.api,
                "provider": self.provider,
                "baseUrl": self.base_url,
                "input": self.input,
                "inputLimits": self.input_limits,
                "cost": self.cost,
                "headers": self.headers,
                "rank": self.rank,
                "label": self.label,
                "type": self.type,
                "reasoning": self.reasoning if self.type != "chat" else self.reasoning,
                "thinkingLevelMap": self.thinking_level_map,
                "promptCache": self.prompt_cache,
                "contextWindow": self.context_window,
                "maxTokens": self.max_tokens,
                "samplingParams": self.sampling_params,
                "samplingParamsByThinkingLevel": self.sampling_params_by_thinking_level,
                "compat": self.compat,
            }
        )


THINKING_LEVELS = ["minimal", "low", "medium", "high", "xhigh", "max"]
MODEL_THINKING_LEVELS = ["off"] + THINKING_LEVELS
CACHE_RETENTIONS = ["none", "short", "long"]


def now_ms() -> int:
    import time

    return int(time.time() * 1000)