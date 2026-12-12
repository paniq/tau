"""Port of tau-ai/src/models.ts helpers: cost calculation and thinking-level clamping."""

from __future__ import annotations

EXTENDED_THINKING_LEVELS = ["off", "minimal", "low", "medium", "high", "xhigh", "max"]


def get_supported_thinking_levels(model) -> list:
    if not model.reasoning:
        return ["off"]
    thinking_map = model.thinking_level_map or {}
    result = []
    for level in EXTENDED_THINKING_LEVELS:
        if level not in thinking_map:
            mapped = "undefined"
        else:
            mapped = thinking_map[level]
        if mapped is None:
            continue
        if level in ("xhigh", "max") and mapped == "undefined":
            continue
        result.append(level)
    return result


def clamp_thinking_level(model, level: str) -> str:
    available = get_supported_thinking_levels(model)
    if level in available:
        return level
    try:
        requested_index = EXTENDED_THINKING_LEVELS.index(level)
    except ValueError:
        return available[0] if available else "off"
    for i in range(requested_index, len(EXTENDED_THINKING_LEVELS)):
        candidate = EXTENDED_THINKING_LEVELS[i]
        if candidate in available:
            return candidate
    for i in range(requested_index - 1, -1, -1):
        candidate = EXTENDED_THINKING_LEVELS[i]
        if candidate in available:
            return candidate
    return available[0] if available else "off"


def calculate_cost(model, usage):
    """Mutates usage.cost in place, matching the TS original."""
    cost = model.cost or {}
    input_tokens = usage.input + usage.cache_read + usage.cache_write
    rates = cost
    matched_threshold = -1
    for tier in cost.get("tiers") or []:
        if input_tokens > tier["inputTokensAbove"] and tier["inputTokensAbove"] > matched_threshold:
            rates = tier
            matched_threshold = tier["inputTokensAbove"]

    long_write = usage.cache_write_1h or 0
    short_write = usage.cache_write - long_write
    image_rate = cost.get("imageOutput")
    image_tokens = (
        0 if image_rate is None else min(usage.output, usage.image_output if usage.image_output is not None else usage.output)
    )
    rates_input = rates.get("input", 0)
    rates_output = rates.get("output", 0)
    rates_cache_read = rates.get("cacheRead", 0)
    rates_cache_write = rates.get("cacheWrite", 0)
    usage.cost.input = (rates_input / 1000000) * usage.input
    usage.cost.output = (
        rates_output * (usage.output - image_tokens) + (image_rate or 0) * image_tokens
    ) / 1000000
    usage.cost.cache_read = (rates_cache_read / 1000000) * usage.cache_read
    usage.cost.cache_write = (rates_cache_write * short_write + rates_input * 2 * long_write) / 1000000
    usage.cost.total = usage.cost.input + usage.cost.output + usage.cost.cache_read + usage.cost.cache_write
    usage.cost.total_from_provider = False
    return usage.cost