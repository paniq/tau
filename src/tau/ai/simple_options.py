"""Port of tau-ai/src/api/simple-options.ts."""

from __future__ import annotations

from typing import Optional

from .estimate import estimate_context_tokens
from .models import clamp_thinking_level

CONTEXT_SAFETY_TOKENS = 4096
CONTEXT_SAFETY_RATIO = 0.15
MIN_OUTPUT_WITH_RATIO_MARGIN = 32768
MIN_MAX_TOKENS = 1

MIN_ANSWER_TOKENS = 1024

DEFAULT_THINKING_BUDGETS = {"minimal": 1024, "low": 2048, "medium": 8192, "high": 16384}


def clamp_max_tokens_to_context(model, context: dict, max_tokens: int) -> int:
    if model.context_window <= 0:
        return max(MIN_MAX_TOKENS, max_tokens)
    input_tokens = estimate_context_tokens(context)["tokens"]
    import math
    margin = max(CONTEXT_SAFETY_TOKENS, math.ceil(input_tokens * CONTEXT_SAFETY_RATIO))
    room = model.context_window - input_tokens - margin
    if room < MIN_OUTPUT_WITH_RATIO_MARGIN:
        room = min(MIN_OUTPUT_WITH_RATIO_MARGIN, model.context_window - input_tokens - CONTEXT_SAFETY_TOKENS)
    return min(max_tokens, max(MIN_MAX_TOKENS, room))


def resolve_sampling_params(model, thinking_level: str, request_params: Optional[dict]):
    effective = clamp_thinking_level(model, thinking_level)
    level_params = (model.sampling_params_by_thinking_level or {}).get(effective)
    if model.sampling_params or level_params or request_params:
        merged = {}
        merged.update(model.sampling_params or {})
        if level_params:
            merged.update(level_params)
        if request_params:
            merged.update(request_params)
        return merged
    return None


def build_base_options(model, context: dict, options: Optional[dict] = None, api_key: Optional[str] = None) -> dict:
    options = options or {}
    sampling_params = resolve_sampling_params(model, options.get("reasoning") or "off", options.get("samplingParams") or options.get("sampling_params"))
    result = {
        "temperature": options.get("temperature"),
        "samplingParams": sampling_params,
        "maxTokens": clamp_max_tokens_to_context(
            model, context, options.get("maxTokens", options.get("max_tokens", model.max_tokens))
        ),
        "signal": options.get("signal"),
        "apiKey": api_key or options.get("apiKey"),
        "headers": options.get("headers"),
        "identity": options.get("identity"),
        "cacheRetention": options.get("cacheRetention", options.get("cache_retention")),
        "sessionId": options.get("sessionId", options.get("session_id")),
        "timeoutMs": options.get("timeoutMs", options.get("timeout_ms")),
        "maxRetries": options.get("maxRetries", options.get("max_retries")),
        "maxRetryDelayMs": options.get("maxRetryDelayMs", options.get("max_retry_delay_ms")),
        "metadata": options.get("metadata"),
        "env": options.get("env"),
    }
    return {k: v for k, v in result.items() if v is not None}


def clamp_reasoning(effort):
    return "high" if effort in ("xhigh", "max") else effort


def thinking_budget_for_level(reasoning_level: str, custom_budgets=None) -> int:
    budgets = {**DEFAULT_THINKING_BUDGETS, **(custom_budgets or {})}
    level = clamp_reasoning(reasoning_level)
    return budgets[level]


def clamp_thinking_budget_to_answer_room(thinking_budget: int, ceiling: int) -> int:
    return min(thinking_budget, max(0, ceiling - MIN_ANSWER_TOKENS))


def adjust_max_tokens_for_thinking(base_max_tokens, model_max_tokens: int, reasoning_level: str, custom_budgets=None):
    thinking_budget = thinking_budget_for_level(reasoning_level, custom_budgets)
    max_tokens = model_max_tokens if base_max_tokens is None else min(base_max_tokens + thinking_budget, model_max_tokens)
    if max_tokens <= thinking_budget:
        thinking_budget = clamp_thinking_budget_to_answer_room(thinking_budget, max_tokens)
    return {"maxTokens": max_tokens, "thinkingBudget": thinking_budget}