"""The ``ExtensionAPI`` object (the ``pi`` handle) handed to each extension.

This is the Python analogue of node's ``ExtensionAPI``. It is deliberately a thin
facade over the :class:`~tau.extensions.host.ExtensionHost`: extensions call methods
here, the host bridges them to the agent session, tool registry, TUI, and settings.

Only the surface the ported extensions actually use is implemented today (events, tool
and command registration, active-tool control). The method set is easy to grow.
"""

from __future__ import annotations

from typing import Callable, List, Optional


class ExtensionAPI:
    def __init__(self, host, extension_name: str):
        self._host = host
        self._name = extension_name

    @property
    def name(self) -> str:
        return self._name

    # -- events -----------------------------------------------------------------

    def on(self, event: str, handler: Callable) -> Callable:
        """Subscribe to a lifecycle/agent event. Returns an unsubscribe function.

        ``handler`` is called as ``handler(event_dict, ctx)``. Some events consume a
        returned result dict (``tool_result``, ``before_agent_start``, ``message_end``).
        """
        return self._host.bus.on(event, handler)

    # -- tool registration -------------------------------------------------------

    def register_tool(self, tool) -> None:
        """Register a tool definition (dict or object with the ToolDefinition fields).

        Accepts ``name``, ``label``, ``description``, ``promptSnippet``,
        ``promptGuidelines``, ``parameters`` (JSON schema dict), ``outputSchema``,
        ``prepareArguments``, ``executionMode``, ``defaultActive``, and ``execute``.
        """
        self._host.register_tool(tool)

    # -- command registration ----------------------------------------------------

    def register_command(self, name: str, options: dict) -> None:
        """Register a slash command. ``options`` has ``description`` and ``handler(args, ctx)``."""
        self._host.register_command(name, options)

    # -- active tool control -----------------------------------------------------

    def get_active_tools(self) -> List[str]:
        return self._host.get_active_tools()

    def set_active_tools(self, tool_names: List[str]) -> None:
        self._host.set_active_tools(tool_names)

    # -- misc ----------------------------------------------------------------------

    def notify(self, message: str, level: str = "info") -> None:
        self._host.notify(message, level)

    def get_flag(self, name: str):
        return self._host.get_flag(name)
