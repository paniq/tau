"""The JSON snapshot a browser renders when it loads or refreshes.

Events carry what changed; this carries everything at once, so a fresh tab (or
a reconnect that fell out of the hub's ring buffer) can rebuild the transcript
from the session instead of replaying history through the event stream.
"""

from __future__ import annotations

from typing import Optional

from .serialize import jsonable

VISIBLE_ROLES = ("user", "assistant", "toolResult", "custom")


def _model_summary(model) -> Optional[dict]:
    if model is None:
        return None
    provider = getattr(model, "provider", None) or (model.get("provider") if isinstance(model, dict) else None)
    model_id = getattr(model, "id", None) or (model.get("id") if isinstance(model, dict) else None)
    name = getattr(model, "name", None) or (model.get("name") if isinstance(model, dict) else None)
    context_window = getattr(model, "context_window", 0) or (model.get("contextWindow", 0) if isinstance(model, dict) else 0)
    max_tokens = getattr(model, "max_tokens", 0) or (model.get("maxTokens", 0) if isinstance(model, dict) else 0)
    reasoning = getattr(model, "reasoning", False) or (model.get("reasoning", False) if isinstance(model, dict) else False)
    return {
        "provider": provider,
        "id": model_id,
        "name": name,
        "label": f"{provider}/{model_id}",
        "contextWindow": context_window,
        "maxTokens": max_tokens,
        "reasoning": bool(reasoning),
    }


def build_meta(session, model_runtime=None) -> dict:
    """Everything the header and composer need, without the transcript."""
    agent = session.state

    models = []
    if model_runtime is not None:
        try:
            models = [
                {"provider": m.provider, "id": m.id, "name": m.name, "label": f"{m.provider}/{m.id}"}
                for m in model_runtime.get_available_snapshot()
            ]
        except Exception:
            models = []

    return {
        "cwd": session.cwd,
        "sessionId": session.session_manager.get_session_id(),
        "sessionFile": session.session_file,
        "sessionName": session.session_manager.get_session_name(),
        "running": bool(session.is_streaming),
        "model": _model_summary(agent.model),
        "models": models,
        "thinking": {"current": agent.thinking_level, "levels": list(session.get_available_thinking_levels())},
        "tools": {"active": list(session.get_active_tool_names()), "available": list(session.get_tool_names())},
        "queued": [{"kind": kind, "text": text} for kind, text in session.queued_messages()],
        "context": _context_tokens(session),
    }


def build_state(session, model_runtime=None) -> dict:
    agent = session.state
    messages = [jsonable(m) for m in session.messages if _role_of(m) in VISIBLE_ROLES]
    streaming = getattr(agent, "streaming_message", None)
    return {
        **build_meta(session, model_runtime),
        "messages": messages,
        "streaming": jsonable(streaming) if streaming is not None else None,
    }


def _role_of(message) -> str:
    return message.get("role") if isinstance(message, dict) else getattr(message, "role", None)


def _context_tokens(session) -> dict:
    from ..ai.estimate import estimate_context_tokens

    try:
        estimate = estimate_context_tokens({"messages": list(session.messages)})
    except Exception:
        estimate = {"tokens": 0}
    summary = _model_summary(session.state.model) or {}
    return {"tokens": estimate.get("tokens", 0), "contextWindow": summary.get("contextWindow", 0)}
