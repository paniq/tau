"""hashline-edit-pro — Python port of pi-hashline-edit-pro for tau.

Entry point. ``activate(api)`` is called by the tau extension loader. Tools and commands
are registered here (wired in across the port phases); this module also re-exports the
extension surface the host may introspect.

Ported from https://github.com/YuGiMob/pi-hashline-edit-pro (see CREDITS.md).
"""

from __future__ import annotations


def activate(api):  # pragma: no cover - filled in as tools are wired
    pass
