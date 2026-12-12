"""Context objects handed to extension event handlers and tool executions.

``ExtensionContext`` is dict-like (``ctx.get("cwd")``) so the existing built-in tools
keep working, and also exposes attribute access (``ctx.cwd``, ``ctx.ui.notify(...)``)
so extensions read naturally. The dict keys mirror the legacy ``_make_ctx`` payload
(``cwd``, ``model``, ``sessionManager``, ``thinkingLevel``); everything else lives as
a plain attribute. A fresh context is built per tool call / event dispatch, so values
such as ``model`` never go stale.
"""

from __future__ import annotations

from typing import Any, Optional


class ExtensionUIContext:
    """The ``ctx.ui`` surface: user-facing notifications and custom overlays."""

    def __init__(self, host):
        self._host = host

    def notify(self, message: str, level: str = "info") -> None:
        self._host.notify(message, level)

    def custom(self, factory, options: Optional[dict] = None):
        """Open a custom overlay built by ``factory(app, theme, done)``.

        Returns whatever ``factory`` returns; ``done`` closes the overlay. This is the
        Python analogue of node's ``ctx.ui.custom`` used for the hashline config window.
        """
        return self._host.open_custom_overlay(factory, options or {})


class ExtensionContext(dict):
    """Dict-like + attribute context. See module docstring."""

    _NON_DICT_KEYS = {"_host", "_session", "ui", "mode", "has_ui"}

    def __init__(self, host, session):
        super().__init__()
        agent = session.agent
        self["cwd"] = host.cwd
        self["model"] = agent.model
        self["sessionManager"] = session.session_manager
        self["thinkingLevel"] = agent.thinking_level
        self._host = host
        self._session = session
        self.ui = ExtensionUIContext(host)
        self.mode = host.mode
        self.has_ui = host.has_ui

    def __getattr__(self, name):
        # Only reached when normal attribute lookup fails (dict keys are not attrs).
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name)

    # -- read-only helpers mirroring node's ExtensionContext --------------------

    def is_idle(self) -> bool:
        return not self._session.is_streaming

    def is_project_trusted(self) -> bool:
        from ..coding_agent.trust_manager import is_project_trusted

        return is_project_trusted(self["cwd"])

    def get_thinking_level(self) -> Optional[str]:
        return self["thinkingLevel"]

    def abort(self) -> None:
        self._session.abort()

    def has_pending_messages(self) -> bool:
        return self._session.agent.has_queued_messages()

    def get_system_prompt(self) -> str:
        return self._session.agent.system_prompt

    def shutdown(self) -> None:
        self._host.request_shutdown()
    # -- camelCase aliases matching node's ExtensionContext field names ----------

    @property
    def hasUI(self) -> bool:
        return self.has_ui

    @property
    def signal(self):
        return self._session.agent.signal
