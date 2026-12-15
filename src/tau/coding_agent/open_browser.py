"""Port of utils/open-browser.ts: open a URL in the platform default handler."""

from __future__ import annotations

import subprocess
import sys


def open_browser(target: str) -> None:
    """Open `target` (URL or file path) in the platform browser/default handler.

    Never goes through a shell: cmd.exe and friends re-parse metacharacters in
    the target, which would let a crafted URL inject commands. Best-effort —
    a missing launcher (for example xdg-open) must not crash the caller.
    """
    if sys.platform == "darwin":
        cmd = ["open", target]
    elif sys.platform == "win32":
        cmd = ["rundll32", "url.dll,FileProtocolHandler", target]
    else:
        cmd = ["xdg-open", target]
    try:
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            cwd="/",
        )
    except OSError:
        pass