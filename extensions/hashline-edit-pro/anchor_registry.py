"""Port of src/anchor-registry.ts — a simplified, functional anchor registry.

The node build keeps a per-session registry persisted as sidecar logs with reclaim/GC and
shadow (speculative) state. This Python port keeps a single in-memory registry guarded by a
lock: enough for correct, stable anchor allocation and the undo/write hooks, without the
sidecar log machinery. Anchor alignment across edits uses difflib opcodes (the node build
uses the ``diff`` package's diffArrays).

State that must survive restarts (snapshots, undo) lives in the hash store, not here.
"""

from __future__ import annotations

import difflib
import threading
from typing import Dict, List, Optional, Tuple

from .paths import session_claims_dir
from .hashline.hasher import content_checksum, line_checksum
from .hashline import alphabet
from .hashline.hash import HASH_PROBE_STRIDE, MAX_HASH_LINES
from .utils import assert_line_count, split_lines, splice_all
from .hash_store import get_allocated_state, persist_snapshot
from .constants import ANCHOR_POOL_EXHAUSTED_PREFIX, ANCHOR_RECLAIM_WARNING_CODE, MAX_RECLAIMED_PATHS_REPORTED

MINT_PROBE_LIMIT = 8192


class _Registry:
    def __init__(self):
        self.lock = threading.RLock()
        self.owned: Dict[str, dict] = {}          # anchor -> {"path", "checksum"}
        self.served: Dict[str, Dict[str, str]] = {}  # path -> {anchor -> checksum}
        self.allocated_checksum: Dict[str, str] = {}  # path -> content checksum
        self.last_used_at: Dict[str, int] = {}
        self.usage_clock = 0
        self.probe = 0
        self.reclaimed: List[str] = []

    def touch_path(self, path: str) -> None:
        self.usage_clock += 1
        self.last_used_at[path] = self.usage_clock


_registry: Optional[_Registry] = None
_registry_lock = threading.Lock()


def ensure_registry() -> _Registry:
    global _registry
    with _registry_lock:
        if _registry is None:
            _registry = _Registry()
        return _registry


def reset_registry_for_tests() -> None:
    global _registry
    with _registry_lock:
        _registry = None


def _current() -> _Registry:
    return ensure_registry()


def _mint_anchor(state: _Registry, protect_path: Optional[str] = None) -> str:
    anchor_count = alphabet.anchor_count()
    for _ in range(4):
        for step in range(1, anchor_count + 1):
            idx = (state.probe + step) % anchor_count
            candidate = alphabet.anchor_at(idx)
            if candidate not in state.owned:
                state.probe = idx
                for served in state.served.values():
                    served.pop(candidate, None)
                return candidate
        # Exhausted: evict the least-recently-used path's anchors and retry.
        victim = _reclaim_anchor_space(state, protect_path)
        if victim is None:
            break
    raise ValueError(f"{ANCHOR_POOL_EXHAUSTED_PREFIX}; use write for very large files.")


def _reclaim_anchor_space(state: _Registry, protect_path: Optional[str]) -> Optional[str]:
    victim = None
    victim_time = float("inf")
    for entry in state.owned.values():
        path = entry["path"]
        if path == protect_path:
            continue
        t = state.last_used_at.get(path, -1)
        if t < victim_time:
            victim_time = t
            victim = path
    if victim is None:
        return None
    _evict_path(state, victim)
    state.reclaimed.append(victim)
    return victim


def _evict_path(state: _Registry, path: str) -> List[str]:
    anchors = []
    for anchor, entry in list(state.owned.items()):
        if entry["path"] == path:
            anchors.append(anchor)
            del state.owned[anchor]
    state.served.pop(path, None)
    state.allocated_checksum.pop(path, None)
    state.last_used_at.pop(path, None)
    return anchors


def _fresh_allocation(state: _Registry, path: str, lines, checksums) -> List[str]:
    """Assign anchors when there is no previous allocation to align against.

    Anchors this session already owns for the same line checksum are reused first, so
    unchanged lines keep their anchor even when the stored snapshot no longer matches.
    Anything else gets a content-based anchor (xxh32 -> table index) with a probe around
    collisions, falling back to minting a free slot.
    """
    from .hashline.hash import anchor_index
    from .hashline.hasher import hash_source
    from .utils import get_cached

    anchor_count = alphabet.anchor_count()
    reuse_index: Dict[str, List[str]] = {}
    for anchor, entry in state.owned.items():
        if entry["path"] == path:
            reuse_index.setdefault(entry["checksum"], []).append(anchor)
    reuse_taken: Dict[str, int] = {}

    anchors = []
    cache = {}
    used_this_call = set()
    for line, checksum in zip(lines, checksums):
        candidates = reuse_index.get(checksum) or []
        taken = reuse_taken.get(checksum, 0)
        reuse_taken[checksum] = taken + 1
        if taken < len(candidates):
            candidate = candidates[taken]
        else:
            c = get_cached(cache, line, hash_source)
            base_idx = anchor_index(c)
            for step in range(anchor_count):
                idx = (base_idx + step * HASH_PROBE_STRIDE) % anchor_count
                probe = alphabet.anchor_at(idx)
                if probe not in state.owned and probe not in used_this_call:
                    candidate = probe
                    break
            else:
                candidate = _mint_anchor(state, path)
        used_this_call.add(candidate)
        state.owned[candidate] = {"path": path, "checksum": checksum}
        anchors.append(candidate)
    return anchors


def _compute_parts(prev_checksums, new_checksums):
    """Align prev/new line checksums into equal/added/removed parts via difflib."""
    if prev_checksums is None:
        return [("equal", 0, 0, 0, len(new_checksums), False)]
    sm = difflib.SequenceMatcher(a=prev_checksums, b=new_checksums, autojunk=False)
    parts = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            parts.append(("equal", i1, i2, j1, j2, False))
        elif tag == "replace":
            parts.append(("replace", i1, i2, j1, j2, False))
        elif tag == "delete":
            parts.append(("removed", i1, i2, j1, j1, True))
        elif tag == "insert":
            parts.append(("added", j1, j1, j1, j2, False))
    return parts


def align_ownership(path: str, prev_anchors, prev_checksums, new_checksums, state=None) -> dict:
    state = state or _current()
    with state.lock:
        anchors = [None] * len(new_checksums)
        freed = []
        minted = []
        if prev_anchors:
            parts = _compute_parts(prev_checksums, new_checksums)
            for kind, i1, i2, j1, j2, _ in parts:
                if kind == "added":
                    for k in range(j2 - j1):
                        checksum = new_checksums[j1 + k]
                        anchor = _mint_anchor(state, path)
                        state.owned[anchor] = {"path": path, "checksum": checksum}
                        minted.append(anchor)
                        anchors[j1 + k] = anchor
                elif kind == "removed":
                    for k in range(i2 - i1):
                        anchor = prev_anchors[i1 + k]
                        entry = state.owned.get(anchor)
                        if entry and entry["path"] == path:
                            del state.owned[anchor]
                            freed.append(anchor)
                else:  # equal or replace: keep prev anchors where they still belong to path
                    for k in range(j2 - j1):
                        prev_idx = i1 + (k if kind == "equal" else k)
                        new_idx = j1 + k
                        checksum = new_checksums[new_idx]
                        if kind == "equal" and prev_idx < len(prev_anchors):
                            anchor = prev_anchors[prev_idx]
                            entry = state.owned.get(anchor)
                            if entry and entry["path"] != path:
                                anchor = _mint_anchor(state, path)
                                state.owned[anchor] = {"path": path, "checksum": checksum}
                                minted.append(anchor)
                            else:
                                state.owned[anchor] = {"path": path, "checksum": checksum}
                            anchors[new_idx] = anchor
                        else:
                            anchor = _mint_anchor(state, path)
                            state.owned[anchor] = {"path": path, "checksum": checksum}
                            minted.append(anchor)
                            anchors[new_idx] = anchor
        else:
            anchors = _fresh_allocation(state, path, new_checksums, new_checksums)
        return {"anchors": anchors, "freed": freed, "minted": minted}


def _snapshot_matches_allocation(path: str, checksum: str, state=None) -> bool:
    state = state or _current()
    allocated = state.allocated_checksum.get(path)
    return allocated is None or allocated == checksum


def _shadow_state(state: _Registry) -> _Registry:
    """A registry copy for a dry run: same claims to allocate against, no writes back."""
    shadow = _Registry()
    shadow.owned = dict(state.owned)
    shadow.allocated_checksum = dict(state.allocated_checksum)
    shadow.last_used_at = dict(state.last_used_at)
    shadow.probe = state.probe
    return shadow


def allocate_file_anchors(store, path: str, content: str, options=None) -> List[str]:
    options = options or {}
    state = _shadow_state(_current()) if options.get("dry_run") else _current()
    with state.lock:
        state.touch_path(path)
        lines = split_lines(content)
        assert_line_count(len(lines), path, MAX_HASH_LINES)
        checksums = [line_checksum(line) for line in lines]

        prev_anchors = None
        prev_checksums = None
        previous = options.get("previous")
        if previous:
            prev_anchors = previous["hashes"]
            prev_checksums = [line_checksum(line) for line in split_lines(previous["content"])]
        else:
            previous_state = get_allocated_state(store, path, True)
            if previous_state and _snapshot_matches_allocation(path, previous_state["contentChecksum"], state):
                prev_anchors = previous_state["anchors"]
                prev_checksums = previous_state["checksums"]
                if prev_checksums is None and previous_state["contentChecksum"] == content_checksum(content):
                    prev_checksums = checksums

        if prev_anchors:
            aligned = align_ownership(path, prev_anchors, prev_checksums, checksums, state)
            anchors = aligned["anchors"]
        else:
            anchors = _fresh_allocation(state, path, lines, checksums)

        state.allocated_checksum[path] = content_checksum(content)
        if options.get("persist", True):
            persist_snapshot(store, path, content, anchors, checksums)
        return anchors


def free_anchors(path: str, anchors=None) -> None:
    state = _current()
    with state.lock:
        if anchors is None:
            _evict_path(state, path)
            return
        for anchor in anchors:
            if anchor in state.owned:
                del state.owned[anchor]
            served = state.served.get(path)
            if served:
                served.pop(anchor, None)


def free_anchors_for_paths(paths) -> None:
    state = _current()
    targets = set(paths)
    with state.lock:
        for anchor, entry in list(state.owned.items()):
            if entry["path"] in targets:
                del state.owned[anchor]
        for path in targets:
            state.served.pop(path, None)
            state.allocated_checksum.pop(path, None)
            state.last_used_at.pop(path, None)


def clear_registry() -> None:
    state = _current()
    with state.lock:
        state.owned.clear()
        state.served.clear()
        state.allocated_checksum.clear()
        state.last_used_at.clear()
        state.reclaimed.clear()


def served_for_path(path: str):
    return _current().served.get(path)


def mark_served(path: str, entries, scope=None) -> None:
    state = _current()
    with state.lock:
        served = state.served.setdefault(path, {})
        if scope is not None:
            for anchor in list(served.keys()):
                if anchor not in scope:
                    del served[anchor]
        for anchor, checksum in entries:
            served[anchor] = checksum


def owner_of(anchor: str):
    return _current().owned.get(anchor)


def owners_for_path(path: str) -> Dict[str, str]:
    claims = {}
    for anchor, entry in _current().owned.items():
        if entry["path"] == path:
            claims[anchor] = entry["checksum"]
    return claims


def adopt_anchors(path: str, entries) -> None:
    state = _current()
    with state.lock:
        state.touch_path(path)
        served = state.served.setdefault(path, {})
        for anchor, checksum in entries:
            if alphabet.HASH_RE.match(anchor) is None:
                continue
            existing = state.owned.get(anchor)
            if existing and existing["path"] != path:
                continue
            state.owned[anchor] = {"path": path, "checksum": checksum}
            served[anchor] = checksum


def take_reclaimed_paths() -> List[str]:
    state = _current()
    with state.lock:
        reclaimed = state.reclaimed[:]
        state.reclaimed.clear()
        return reclaimed


def format_anchor_reclaim_notice(paths) -> Optional[str]:
    unique = list(dict.fromkeys(paths))
    if not unique:
        return None
    shown = unique[:MAX_RECLAIMED_PATHS_REPORTED]
    more = len(unique) - len(shown)
    listed = ", ".join(shown) + (f" (+{more} more)" if more > 0 else "")
    return (
        f"{ANCHOR_RECLAIM_WARNING_CODE} The session's anchor quota is nearly exhausted; freed all "
        f"anchors of {listed}, the files least recently read or edited. Read each freed file again "
        "before editing it; for read-heavy work, ask the user to run /clear-anchors or start a new session."
    )


# -- session context (simplified: a single global registry, no per-session isolation) ----

def session_key_for(ctx) -> Optional[str]:
    sm = getattr(ctx, "session_manager", None) if ctx is not None else None
    if sm is None and isinstance(ctx, dict):
        sm = ctx.get("sessionManager")
    get_file = getattr(sm, "get_session_file", None) if sm is not None else None
    if callable(get_file):
        return get_file()
    return None


def session_context_readable(ctx) -> bool:
    return True


def with_anchor_session(ctx, fn):
    return fn()


def init_registry(session_file=None) -> str:
    ensure_registry()
    return ""


def gc_registry_sidecars() -> None:
    return None


def release_registry_session(key) -> None:
    return None
