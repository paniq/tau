"""Port of src/hash-store.ts (+ hash-store/validation, retry, cache) — SQLite persistence.

Stores per-file anchor snapshots (so anchors stay stable across edits) and undo records.
Uses the stdlib ``sqlite3``; a single cached connection guarded by a lock is shared across
threads (tau runs tools concurrently). The Python build keeps its own state directory and
does not migrate the node build's legacy store.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from collections import OrderedDict
from typing import Optional

from .paths import hash_store_path, hash_store_dir, ensure_dirs
from .utils import split_lines
from .hashline.hasher import content_checksum, line_checksum
from .hashline.alphabet import HASH_RE
from .constants import HASH_STORE_VERSION, HASH_STORE_BUSY_TIMEOUT
from .line_endings import count_newlines

STORE_NOT_OPEN_MESSAGE = "Hash store is not open; transactional update aborted"

SNAPSHOT_CACHE_LIMIT = 256
_snapshot_cache: "OrderedDict[str, dict]" = OrderedDict()
_cache_lock = threading.Lock()
_db_lock = threading.RLock()

_cached_db: Optional["_Store"] = None
_db_path: Optional[str] = None


def _is_valid_hash_list(value) -> bool:
    if not isinstance(value, list):
        return False
    for h in value:
        if not isinstance(h, str) or HASH_RE.match(h) is None:
            return False
    return len(set(value)) == len(value)


def _parse_hash_list(raw, on_invalid, context: Optional[str] = None):
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        on_invalid()
        return None
    if not _is_valid_hash_list(parsed):
        on_invalid()
        return None
    return parsed


def _parse_stored_hashes(row, on_invalid):
    if not row:
        return None
    return _parse_hash_list(row["hashes"], on_invalid)


def _is_corruption_error(error) -> bool:
    message = str(error).lower()
    return any(word in message for word in ("corrupt", "not a database", "malformed", "database disk image"))


class _Store:
    def __init__(self, path: str):
        self.path = path
        self.conn = sqlite3.connect(path, timeout=HASH_STORE_BUSY_TIMEOUT / 1000.0, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA synchronous = NORMAL")
        self._build_schema()

    def _exec(self, sql: str):
        with _db_lock:
            self.conn.execute(sql)

    def _build_schema(self):
        c = self.conn
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS snapshots (
                path TEXT PRIMARY KEY,
                checksum TEXT NOT NULL,
                line_count INTEGER NOT NULL,
                hashes TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS undo (
                path TEXT PRIMARY KEY,
                content TEXT NOT NULL,
                bom TEXT NOT NULL,
                ending TEXT NOT NULL,
                separators TEXT,
                hashes TEXT NOT NULL,
                result_content TEXT NOT NULL,
                result_separators TEXT,
                updated_at INTEGER NOT NULL
            );
            """
        )
        for ddl in (
            "ALTER TABLE snapshots ADD COLUMN line_checksums TEXT",
            "ALTER TABLE undo ADD COLUMN mode INTEGER",
            "ALTER TABLE undo ADD COLUMN separators TEXT",
            "ALTER TABLE undo ADD COLUMN result_separators TEXT",
        ):
            try:
                c.execute(ddl)
            except sqlite3.OperationalError:
                pass  # duplicate column
        row = c.execute("SELECT value FROM meta WHERE key = 'version'").fetchone()
        if row and row[0] != str(HASH_STORE_VERSION):
            c.execute("DELETE FROM snapshots")
            c.execute("DELETE FROM undo")
        c.execute(
            "INSERT INTO meta (key, value) VALUES ('version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(HASH_STORE_VERSION),),
        )
        c.commit()

    def close(self):
        try:
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass
        try:
            self.conn.close()
        except sqlite3.Error:
            pass


def _cache_get(path: str):
    with _cache_lock:
        entry = _snapshot_cache.get(path)
        if entry is not None:
            _snapshot_cache.move_to_end(path)
        return entry


def _cache_set(path: str, checksum: str, line_count: int, hashes):
    with _cache_lock:
        _snapshot_cache.pop(path, None)
        _snapshot_cache[path] = {"checksum": checksum, "lineCount": line_count, "hashes": list(hashes)}
        if len(_snapshot_cache) > SNAPSHOT_CACHE_LIMIT:
            _snapshot_cache.popitem(last=False)


def _cache_delete(path: str):
    with _cache_lock:
        _snapshot_cache.pop(path, None)


def load_hash_store():
    """Open (or reuse) the hash store. Returns a dict handle for the store functions."""
    global _cached_db, _db_path
    path = hash_store_path()
    with _db_lock:
        if _cached_db is not None and _db_path == path:
            return _cached_db
        if _cached_db is not None:
            _cached_db.close()
            _cached_db = None
        ensure_dirs()
        _cached_db = _Store(path)
        _db_path = path
        _snapshot_cache.clear()
        return _cached_db


def shutdown_hash_store() -> None:
    global _cached_db, _db_path
    with _db_lock:
        if _cached_db is not None:
            _cached_db.close()
            _cached_db = None
        _db_path = None
        _snapshot_cache.clear()


def _require_store():
    if _cached_db is None:
        raise ValueError(STORE_NOT_OPEN_MESSAGE)
    return _cached_db


def with_store(fn) -> None:
    """Run ``fn`` inside an immediate transaction."""
    store = _require_store()
    with _db_lock:
        conn = store.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            fn()
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            raise


def get_snapshot(store, path: str, content: str, delete_corrupt: bool = True):
    checksum = content_checksum(content)
    line_count = len(split_lines(content))
    cached = _cache_get(path)
    if cached and cached["checksum"] == checksum and cached["lineCount"] == line_count:
        return list(cached["hashes"])
    with _db_lock:
        row = store.conn.execute(
            "SELECT hashes FROM snapshots WHERE path = ? AND checksum = ? AND line_count = ?",
            (path, checksum, line_count),
        ).fetchone()

    def on_invalid():
        if delete_corrupt:
            with _db_lock:
                store.conn.execute("DELETE FROM snapshots WHERE path = ?", (path,))
                store.conn.commit()
        _cache_delete(path)

    parsed = _parse_stored_hashes({"hashes": row[0]} if row else None, on_invalid)
    if parsed is None:
        return None
    _cache_set(path, checksum, line_count, parsed)
    return parsed


def upsert_snapshot(store, path: str, checksum: str, line_count: int, hashes, line_checksums=None) -> None:
    with _db_lock:
        store.conn.execute(
            "INSERT INTO snapshots (path, checksum, line_count, hashes, line_checksums, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(path) DO UPDATE SET checksum = excluded.checksum, line_count = excluded.line_count, "
            "hashes = excluded.hashes, line_checksums = excluded.line_checksums, updated_at = excluded.updated_at",
            (path, checksum, line_count, json.dumps(hashes), json.dumps(line_checksums) if line_checksums else "", int(time.time() * 1000)),
        )
        store.conn.commit()
    _cache_set(path, checksum, line_count, hashes)


def persist_snapshot(store, path: str, content: str, hashes, line_checksums=None) -> None:
    upsert_snapshot(store, path, content_checksum(content), len(split_lines(content)), hashes, line_checksums)


def get_allocated_state(store, path: str, delete_corrupt: bool = True):
    with _db_lock:
        row = store.conn.execute(
            "SELECT checksum, hashes, line_checksums FROM snapshots WHERE path = ?", (path,)
        ).fetchone()
    if not row or not isinstance(row[0], str):
        return None

    def on_invalid():
        if delete_corrupt:
            with _db_lock:
                store.conn.execute("DELETE FROM snapshots WHERE path = ?", (path,))
                store.conn.commit()
        _cache_delete(path)

    anchors = _parse_stored_hashes({"hashes": row[1]}, on_invalid)
    if anchors is None:
        return None
    checksums = None
    if isinstance(row[2], str) and len(row[2]) > 0:
        try:
            parsed = json.loads(row[2])
            if isinstance(parsed, list) and all(isinstance(c, str) for c in parsed):
                checksums = parsed
        except (ValueError, TypeError):
            checksums = None
    if checksums is not None and len(checksums) != len(anchors):
        return None
    return {"anchors": anchors, "checksums": checksums, "contentChecksum": row[0]}


def upsert_undo(store, path: str, entry: dict) -> None:
    with _db_lock:
        store.conn.execute(
            "INSERT INTO undo (path, content, bom, ending, separators, hashes, result_content, result_separators, mode, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(path) DO UPDATE SET content = excluded.content, bom = excluded.bom, ending = excluded.ending, "
            "separators = excluded.separators, hashes = excluded.hashes, result_content = excluded.result_content, "
            "result_separators = excluded.result_separators, mode = excluded.mode, updated_at = excluded.updated_at",
            (
                path,
                entry["content"],
                entry["bom"],
                entry["ending"],
                json.dumps(entry["separators"]) if entry.get("separators") else None,
                json.dumps(entry["hashes"]),
                entry["resultContent"],
                json.dumps(entry["resultSeparators"]) if entry.get("resultSeparators") else None,
                entry.get("mode") if isinstance(entry.get("mode"), int) else None,
                int(time.time() * 1000),
            ),
        )
        store.conn.commit()


def _parse_separators(raw):
    if raw is None or raw == "":
        return {"ok": True}
    if not isinstance(raw, str):
        return {"ok": False}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return {"ok": False}
    if not isinstance(parsed, list) or not all(e in ("\n", "\r", "\r\n") for e in parsed):
        return {"ok": False}
    return {"ok": True, "value": parsed}


def get_undo_entry(store, path: str):
    with _db_lock:
        row = store.conn.execute(
            "SELECT content, bom, ending, separators, hashes, result_content, result_separators, mode "
            "FROM undo WHERE path = ?",
            (path,),
        ).fetchone()
    if not row:
        return None
    content, bom, ending, separators_raw, hashes_raw, result_content, result_separators_raw, mode = row

    def on_invalid():
        with _db_lock:
            store.conn.execute("DELETE FROM undo WHERE path = ?", (path,))
            store.conn.commit()

    parsed = _parse_stored_hashes({"hashes": hashes_raw}, on_invalid)
    if parsed is None:
        return None
    if len(split_lines(content)) != len(parsed):
        on_invalid()
        return None
    separators = _parse_separators(separators_raw)
    result_separators = _parse_separators(result_separators_raw)
    if (
        not separators["ok"]
        or not result_separators["ok"]
        or (separators.get("value") is not None and len(separators["value"]) != count_newlines(content))
        or (
            result_separators.get("value") is not None
            and len(result_separators["value"]) != count_newlines(result_content)
        )
    ):
        on_invalid()
        return None
    entry = {
        "content": content,
        "bom": bom,
        "ending": ending,
        "hashes": parsed,
        "resultContent": result_content,
    }
    if separators.get("value") is not None:
        entry["separators"] = separators["value"]
    if result_separators.get("value") is not None:
        entry["resultSeparators"] = result_separators["value"]
    if isinstance(mode, int):
        entry["mode"] = mode
    return entry


def delete_undo(store, path: str) -> None:
    with _db_lock:
        store.conn.execute("DELETE FROM undo WHERE path = ?", (path,))
        store.conn.commit()


def prune_missing(store):
    with _db_lock:
        rows = store.conn.execute("SELECT path FROM snapshots").fetchall()
    missing = []
    for (path,) in rows:
        if not os.path.exists(path):
            missing.append(path)
    if not missing:
        return []
    with_store(lambda: [store.conn.execute("DELETE FROM snapshots WHERE path = ?", (p,)) for p in missing])
    for path in missing:
        _cache_delete(path)
    return missing


def prune_expired_undo(store, retention_days: float, now_ms: Optional[int] = None):
    if not retention_days or retention_days <= 0:
        return []
    now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    cutoff = now_ms - retention_days * 24 * 60 * 60 * 1000
    with _db_lock:
        rows = store.conn.execute("SELECT path FROM undo WHERE updated_at < ?", (cutoff,)).fetchall()
    paths = [row[0] for row in rows if isinstance(row[0], str)]
    if not paths:
        return []
    with_store(lambda: [store.conn.execute("DELETE FROM undo WHERE path = ?", (p,)) for p in paths])
    return paths
