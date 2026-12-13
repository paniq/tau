"""The extension host: bridges extension registrations and events to tau internals.

One host is created per :class:`~tau.coding_agent.agent_session.AgentSession`. It owns
the event bus, the command registry, and the glue that lets an extension's ``register_tool``
/``register_command``/``set_active_tools``/``notify``/overlay calls reach the session,
the tool registry, and the TUI. It also fires the lifecycle events (``session_start``,
``before_agent_start``, ``model_select``, ``session_shutdown``) and forwards agent events
(``message_end``, ``turn_end``, ...) plus tool results to subscribed handlers.
"""

from __future__ import annotations

import sys
import threading
from typing import Any, Callable, Dict, List, Optional

from ..agent_core.agent_loop import AgentTool
from .bus import EventBus
from .context import ExtensionContext


def _field(source, *keys, default=None):
    """Read the first present key from a dict or attribute off an object."""
    for key in keys:
        if isinstance(source, dict):
            if key in source:
                return source[key]
        elif hasattr(source, key):
            return getattr(source, key)
    return default


class ExtensionHost:
    def __init__(
        self,
        session,
        settings_manager,
        model_runtime,
        cwd: str,
        agent_dir: str,
        mode: str = "print",
        has_ui: bool = False,
    ):
        self.session = session
        self.settings = settings_manager
        self.model_runtime = model_runtime
        self.cwd = cwd
        self.agent_dir = agent_dir
        self.mode = mode
        self.has_ui = has_ui

        self.bus = EventBus()
        self.commands: Dict[str, dict] = {}
        self.flags: Dict[str, Any] = {}
        self._tool_renderers: Dict[str, dict] = {}
        self._extensions: List[dict] = []
        self.app = None  # the TUI, attached later via attach_app()
        self.shutdown_requested = False
        session.extension_host = self

        self.session.subscribe(self._on_session_event)
        self.session.agent.after_tool_call = self._after_tool_call
        self.session.agent.before_tool_call = self._before_tool_call

    # -- context ------------------------------------------------------------------

    def make_context(self) -> ExtensionContext:
        return ExtensionContext(self, self.session)

    # -- TUI attachment -----------------------------------------------------------

    def attach_app(self, app) -> None:
        self.app = app

    def notify(self, message: str, level: str = "info") -> None:
        if self.app is not None:
            self.app.set_status(message)
            return
        # Non-interactive: surface warnings/errors on stderr, drop info chatter.
        if level in ("warning", "error"):
            print(f"[extension] {message}", file=sys.stderr)

    def open_custom_overlay(self, factory, options: dict):
        if self.app is not None and hasattr(self.app, "open_extension_overlay"):
            return self.app.open_extension_overlay(factory, options)
        return None

    def request_shutdown(self) -> None:
        self.shutdown_requested = True
        if self.app is not None:
            self.app.should_exit = True
            self.app._mark_dirty()

    # -- tool registration ----------------------------------------------------------

    def register_tool(self, defn) -> None:
        name = _field(defn, "name")
        if not name:
            raise ValueError("extension tool definition is missing a name")
        execute = _field(defn, "execute")
        if execute is None:
            raise ValueError(f"extension tool '{name}' is missing execute()")

        host = self

        def wrap(execute):
            def wrapped(tool_call_id, params, signal=None, on_update=None, _ctx=None):
                # Extension tools always receive the rich ExtensionContext, regardless
                # of the plain-dict ctx the session would inject.
                return execute(tool_call_id, params, signal, on_update, host.make_context())

            return wrapped

        tool = AgentTool(
            name=name,
            description=_field(defn, "description", default="") or "",
            parameters=_field(defn, "parameters", default={}) or {},
            label=_field(defn, "label", default=name) or name,
            execute=wrap(execute),
            prepare_arguments=_field(defn, "prepareArguments", "prepare_arguments"),
            output_schema=_field(defn, "outputSchema", "output_schema"),
            execution_mode=_field(defn, "executionMode", "execution_mode"),
        )
        self._tool_renderers[name] = {
            "renderCall": _field(defn, "renderCall", "render_call"),
            "renderResult": _field(defn, "renderResult", "render_result"),
            "renderShell": _field(defn, "renderShell", "render_shell"),
            # An optional (args, ctx, signal) -> {"diff"|"path"|"error"} function the TUI
            # runs while the tool call's arguments stream in, to preview the edit.
            "preview": _field(defn, "preview", "preview_fn"),
        }
        snippet = _field(defn, "promptSnippet", "prompt_snippet")
        # pi-shaped system prompt: extensions contribute snippets, not guideline bullets.
        # The hashline rules block measured as the main suppressor of reasoning on the
        # current server (pi's prompt with those rules drops 8/10 -> 2/10).
        self.session.register_tool(tool, snippet, None)

        default_active = _field(defn, "defaultActive", "default_active", default=True)
        if default_active:
            self._activate_tool(name)

    def get_tool_renderers(self, name: str) -> Optional[dict]:
        return self._tool_renderers.get(name)

    def _activate_tool(self, name: str) -> None:
        active = self.session.get_active_tool_names()
        if name in active:
            # Re-registration (e.g. an extension refreshing a tool): rebuild so the
            # active list picks up the new tool object.
            self.session.set_active_tools_by_name(active)
        else:
            self.session.set_active_tools_by_name([*active, name])

    def get_active_tools(self) -> List[str]:
        return self.session.get_active_tool_names()

    def set_active_tools(self, tool_names: List[str]) -> None:
        self.session.set_active_tools_by_name(list(tool_names))

    # -- command + flag registration ------------------------------------------------

    def register_command(self, name: str, options: dict) -> None:
        self.commands[name] = {
            "description": options.get("description", ""),
            "handler": options.get("handler"),
        }

    def get_commands(self) -> Dict[str, dict]:
        return self.commands

    def register_flag(self, name: str, options: dict) -> None:
        self.flags[name] = options.get("default")

    def get_flag(self, name: str):
        return self.flags.get(name)

    # -- agent event forwarding -----------------------------------------------------

    _FORWARDED_EVENTS = {
        "agent_start",
        "turn_start",
        "turn_end",
        "message_start",
        "message_end",
        "tool_execution_start",
        "tool_execution_update",
        "tool_execution_end",
        "agent_end",
    }

    def _on_session_event(self, event: dict) -> None:
        etype = event.get("type")
        if etype in self._FORWARDED_EVENTS and self.bus.handlers(etype):
            self.bus.emit(etype, event, self.make_context())


    def _before_tool_call(self, payload: dict, signal):
        """Bridge the blockable ``tool_call`` event through the loop's before_tool_call hook."""
        if not self.bus.handlers("tool_call"):
            return None
        tool_call = payload["toolCall"]
        tool_name = tool_call.name if not isinstance(tool_call, dict) else tool_call.get("name")
        event = {
            "type": "tool_call",
            "toolName": tool_name,
            "input": payload.get("args"),
        }
        ctx = self.make_context()
        for handler in self.bus.handlers("tool_call"):
            result = handler(event, ctx)
            if result and result.get("block"):
                return {"block": True, "reason": result.get("reason") or "Tool execution was blocked"}
        return None
    def _after_tool_call(self, payload: dict, signal):
        """Bridge node's ``tool_result`` event through the loop's after_tool_call hook."""
        if not self.bus.handlers("tool_result"):
            return None
        tool_call = payload["toolCall"]
        tool_name = tool_call.name if not isinstance(tool_call, dict) else tool_call.get("name")
        result = payload["result"]
        event = {
            "type": "tool_result",
            "toolName": tool_name,
            "toolCallId": tool_call.id if not isinstance(tool_call, dict) else tool_call.get("id"),
            "input": payload.get("args"),
            "content": result.content,
            "details": result.details,
            "isError": payload.get("isError"),
            "structuredContent": result.structured_content,
        }
        ctx = self.make_context()
        change = None
        for handler in self.bus.handlers("tool_result"):
            returned = handler(event, ctx)
            if returned:
                change = returned
        if not change:
            return None
        out = {}
        if "content" in change:
            out["content"] = change["content"]
        if "details" in change:
            out["details"] = change["details"]
        if "structuredContent" in change:
            out["structuredContent"] = change["structuredContent"]
        if "isError" in change:
            out["isError"] = change["isError"]
        return out

    # -- lifecycle events -----------------------------------------------------------

    def fire_session_start(self, reason: str = "startup") -> None:
        self._dispatch("session_start", {"type": "session_start", "reason": reason})

    def fire_session_shutdown(self, reason: str = "quit") -> None:
        self._dispatch("session_shutdown", {"type": "session_shutdown", "reason": reason})

    def fire_model_select(self, model) -> None:
        self._dispatch("model_select", {"type": "model_select", "model": model})

    def fire_before_agent_start(self):
        """Fire ``before_agent_start``; returns ``(custom_messages, system_prompt)``.

        ``custom_messages`` is a list of ``{"customType", "content", "display", "details"}``
        dicts the caller should prepend to the run; ``system_prompt`` is an override string
        or None.
        """
        if not self.bus.handlers("before_agent_start"):
            return [], None
        event = {"type": "before_agent_start"}
        ctx = self.make_context()
        messages = []
        system_prompt = None
        for handler in self.bus.handlers("before_agent_start"):
            result = handler(event, ctx)
            if not result:
                continue
            if result.get("message") is not None:
                messages.append(result["message"])
            if result.get("systemPrompt") is not None:
                system_prompt = result["systemPrompt"]
        return messages, system_prompt

    def _dispatch(self, event_name: str, event: dict) -> None:
        ctx = self.make_context()
        for handler in self.bus.handlers(event_name):
            handler(event, ctx)
