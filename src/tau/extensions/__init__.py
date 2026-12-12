"""Python extension system for tau.

Extensions are Python modules that augment tau at runtime: they register tools and
slash commands, subscribe to agent/session lifecycle events, and can modify tool
results. This is the Python analogue of the node build's ``core/extensions`` runtime
(``reference/tau-coding-agent/src/core/extensions``), reimplemented natively for
Python instead of loading TypeScript through jiti.

Discovery mirrors the node mechanism: extension paths come from the ``packages``
array in ``settings.json`` (resolved relative to the agent dir), plus the standard
``<agentDir>/extensions`` and ``<cwd>/.tau/extensions`` directories. A package entry
may be commented out by prefixing its path with ``#`` (JSON has no comments).

Unlike the rest of tau, extensions are *not* held to the stdlib-only rule — an
extension may declare and use third-party dependencies.
"""

from .api import ExtensionAPI
from .bus import EventBus
from .context import ExtensionContext, ExtensionUIContext
from .host import ExtensionHost
from .loader import discover_extension_paths, load_extensions

__all__ = [
    "ExtensionAPI",
    "EventBus",
    "ExtensionContext",
    "ExtensionUIContext",
    "ExtensionHost",
    "discover_extension_paths",
    "load_extensions",
]
