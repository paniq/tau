"""Port of tau-ai/src/utils/error-body.ts: provider HTTP error normalization."""

from __future__ import annotations

import json
from typing import Optional

MAX_PROVIDER_ERROR_BODY_CHARS = 4000
MAX_CAUSE_DEPTH = 5


class NormalizedProviderError:
    def __init__(self, status=None, body=None, message="", message_carries_body=False):
        self.status = status
        self.body = body
        self.message = message
        self.message_carries_body = message_carries_body


def safe_json_stringify(value) -> str:
    try:
        return json.dumps(value)
    except Exception:
        return str(value)


def _extract_status(error) -> Optional[int]:
    for attr in ("statusCode", "status"):
        value = getattr(error, attr, None)
        if isinstance(value, int):
            return value
    metadata = getattr(error, "$metadata", None)
    if isinstance(metadata, dict) and isinstance(metadata.get("httpStatusCode"), int):
        return metadata["httpStatusCode"]
    response = getattr(error, "$response", None)
    if isinstance(response, dict) and isinstance(response.get("statusCode"), int):
        return response["statusCode"]
    return None


def _is_plain_non_empty_object(value) -> bool:
    return isinstance(value, dict) and len(value) > 0


def _pick_body_text(error):
    body = getattr(error, "body", None)
    if isinstance(body, str):
        return body
    err = getattr(error, "error", None)
    if _is_plain_non_empty_object(err):
        return safe_json_stringify(err)
    response = getattr(error, "$response", None)
    if isinstance(response, dict):
        response_body = response.get("body")
        if isinstance(response_body, str):
            return response_body
        if _is_plain_non_empty_object(response_body):
            return safe_json_stringify(response_body)
    return None


def truncate_error_text(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return f"{text[:max_chars]}... [truncated {len(text) - max_chars} chars]"


def with_cause_detail(error: Exception) -> str:
    deepest = None
    current = error.__cause__ or error.__context__
    depth = 0
    while isinstance(current, BaseException) and depth < MAX_CAUSE_DEPTH:
        deepest = current
        current = deepest.__cause__ or deepest.__context__
        depth += 1
    if deepest is None:
        return str(error)
    detail = (str(deepest) or type(deepest).__name__).strip()
    code = getattr(deepest, "code", None)
    if isinstance(code, (str, int)) and str(code) not in detail:
        detail = f"{detail} ({code})" if detail else str(code)
    if not detail or detail in str(error):
        return str(error)
    return f"{error}: {detail}" if str(error) else detail


def normalize_provider_error(error) -> NormalizedProviderError:
    if not isinstance(error, BaseException):
        return NormalizedProviderError(message=safe_json_stringify(error), message_carries_body=False)
    status = _extract_status(error)
    body_text = _pick_body_text(error)
    body = None
    if body_text is not None:
        trimmed = body_text.strip()
        if trimmed:
            body = truncate_error_text(trimmed, MAX_PROVIDER_ERROR_BODY_CHARS)
    message_carries_body = body is None or body in str(error)
    message = str(error) if (status is not None or body is not None) else with_cause_detail(error)
    return NormalizedProviderError(
        status=status, body=body, message=message, message_carries_body=message_carries_body
    )


def format_provider_error(norm: NormalizedProviderError, prefix: Optional[str] = None) -> str:
    if norm.message_carries_body or norm.status is None or norm.body is None:
        if prefix is not None and norm.status is not None:
            return f"{prefix} ({norm.status}): {norm.message}"
        return norm.message
    if prefix is not None:
        return f"{prefix} ({norm.status}): {norm.body}"
    return f"{norm.status}: {norm.body}"