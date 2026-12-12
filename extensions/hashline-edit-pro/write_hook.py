"""Port of src/write-hook.ts — refuse writes that copy served hash anchors.

If a ``write`` call's content contains a line carrying an anchor that was served for that
same file (e.g. the model pasted read/grep output back in), the write is blocked so the
anchors are not laundered into the file.
"""

from __future__ import annotations

import re

from .hashline.alphabet import HASH_RUN
from .hashline.hash import HASH_SEP
from .paths import to_cwd
from .utils import abort_if, split_lines
from .fs_write import resolve_in_cwd
from . import anchor_registry

HASH_ECHO_RE = re.compile(rf"^(?: *[0-9]+(?: │ |[:-]│ ))?[+ -]?({HASH_RUN})│")


def find_served_hash_echo(content: str, served):
    served_keys = set(served.keys()) if hasattr(served, "keys") else set(served or ())
    for i, line in enumerate(split_lines(content)):
        match = HASH_ECHO_RE.match(line)
        if not match:
            continue
        hash_value = match.group(1).lower()
        if hash_value in served_keys:
            return {"line": i + 1, "hash": hash_value}
    return None


def served_hash_echo_denial(raw_path: str, content: str, cwd: str, signal=None):
    abort_if(signal)
    resolved = resolve_in_cwd(to_cwd(raw_path, cwd), cwd)["resolved"]
    abort_if(signal)
    served = anchor_registry.served_for_path(resolved)
    if not served:
        return None
    echo = find_served_hash_echo(content, served)
    if not echo:
        return None
    return (
        f"[E_WRITE_HASH_ECHO] Refused write to {raw_path}: line {echo['line']} contains the copied "
        f"{echo['hash']}{HASH_SEP} anchor served for this file. Remove the copied anchors and retry."
    )
