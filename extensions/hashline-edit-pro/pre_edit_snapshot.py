"""Port of src/pre-edit-snapshot.ts.

Before an edit writes, commit_edit records the file's pre-edit state here. A
cross-file copy can then reuse that snapshot as its source preload (instead
of re-reading the file) when the anchors the model sent are all present in
the snapshot's hash list — the snapshot is only valid while the model's view
of the file still matches it.
"""

from __future__ import annotations

_snapshots: dict = {}


def record_pre_edit_snapshot(snapshot: dict) -> None:
    _snapshots[snapshot["absolutePath"]] = snapshot


def pre_edit_snapshot_for(path: str):
    return _snapshots.get(path)


def clear_pre_edit_snapshots() -> None:
    _snapshots.clear()