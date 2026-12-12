"""Port of tau-coding-agent/src/core/session-manager.ts.

Sessions are append-only trees in JSONL files. Entries are plain dicts (the wire
format); messages inside `message` entries are stored as their JSON form.
"""

from __future__ import annotations

import json
import os
import re
import uuid as uuid_module
from datetime import datetime, timezone
from typing import Optional

from ..ai.transcript import get_current_system_message
from ..ai.types import now_ms
from ..ai.uuid import uuidv7
from .config import get_sessions_dir, get_agent_dir
from .messages import create_branch_summary_message, create_compaction_summary_message, create_custom_message
from .paths import normalize_path, paths_equal, resolve_path

CURRENT_SESSION_VERSION = 3
APP_NAME = "tau"


def create_session_id() -> str:
    return uuidv7()


def assert_valid_session_id(session_id: str) -> None:
    if not re.match(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$", session_id):
        raise ValueError(
            "Session id must be non-empty, contain only alphanumeric characters, '-', '_', and '.', "
            "and start and end with an alphanumeric character"
        )


def _generate_id(by_id: dict) -> str:
    for _ in range(100):
        entry_id = str(uuid_module.uuid4())[:8]
        if entry_id not in by_id:
            return entry_id
    return str(uuid_module.uuid4())


def _migrate_v1_to_v2(entries: list) -> None:
    ids: set = set()
    prev_id = None
    for entry in entries:
        if entry.get("type") == "session":
            entry["version"] = 2
            continue
        entry["id"] = _generate_id(ids)
        ids.add(entry["id"])
        entry["parentId"] = prev_id
        prev_id = entry["id"]
        if entry.get("type") == "compaction" and isinstance(entry.get("firstKeptEntryIndex"), int):
            target = entries[entry["firstKeptEntryIndex"]] if entry["firstKeptEntryIndex"] < len(entries) else None
            if target and target.get("type") != "session":
                entry["firstKeptEntryId"] = target["id"]
            del entry["firstKeptEntryIndex"]


def _migrate_v2_to_v3(entries: list) -> None:
    for entry in entries:
        if entry.get("type") == "session":
            entry["version"] = 3
            continue
        if entry.get("type") == "message":
            message = entry.get("message") or {}
            if message.get("role") == "hookMessage":
                message["role"] = "custom"


def migrate_to_current_version(entries: list) -> bool:
    header = next((e for e in entries if e.get("type") == "session"), None)
    version = header.get("version", 1) if header else 1
    if version >= CURRENT_SESSION_VERSION:
        return False
    if version < 2:
        _migrate_v1_to_v2(entries)
    if version < 3:
        _migrate_v2_to_v3(entries)
    return True


def parse_session_entries(content: str) -> list:
    entries = []
    for line in content.strip().split("\n"):
        if not line.strip():
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return entries


def get_latest_compaction_entry(entries: list):
    for entry in reversed(entries):
        if entry.get("type") == "compaction":
            return entry
    return None


def _build_session_path(entries: list, leaf_id=None, by_id: Optional[dict] = None) -> list:
    index = by_id if by_id is not None else {e["id"]: e for e in entries if e.get("id")}
    if leaf_id is None and not entries:
        return []
    leaf = None
    if leaf_id is None:
        leaf = entries[-1] if entries else None
    else:
        leaf = index.get(leaf_id)
    if leaf is None:
        return []
    path = []
    current = leaf
    while current:
        path.append(current)
        parent_id = current.get("parentId")
        current = index.get(parent_id) if parent_id else None
    path.reverse()
    return path


def _get_session_context_settings(path: list) -> dict:
    thinking_level = "off"
    model = None
    for entry in path:
        entry_type = entry.get("type")
        if entry_type == "thinking_level_change":
            thinking_level = entry.get("thinkingLevel")
        elif entry_type == "model_change":
            model = {"provider": entry.get("provider"), "modelId": entry.get("modelId")}
        elif entry_type == "message":
            message = entry.get("message") or {}
            if message.get("role") == "assistant":
                model = {"provider": message.get("provider"), "modelId": message.get("model")}
    return {"thinkingLevel": thinking_level, "model": model}


def _deep_plain(value):
    """Recursively convert dataclasses (with to_dict) into JSON-plain values."""
    if isinstance(value, dict):
        return {k: _deep_plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_deep_plain(v) for v in value]
    if hasattr(value, "to_dict"):
        return _deep_plain(value.to_dict())
    return value


def _message_to_dict(message) -> dict:
    if hasattr(message, "to_dict") and not isinstance(message, dict):
        return message.to_dict()
    return _deep_plain(message)

def session_entry_to_context_messages(entry: dict) -> list:
    entry_type = entry.get("type")
    if entry_type == "message":
        message = entry.get("message") or {}
        role = message.get("role")
        if role == "system" and message.get("content") is None:
            return [{**message, "content": ""}]
        if role in ("user", "assistant", "toolResult") and message.get("content") is None:
            return [{**message, "content": []}]
        return [message]
    if entry_type == "custom_message":
        return [
            create_custom_message(
                entry.get("customType", ""), entry.get("content") or [], entry.get("display", False),
                entry.get("details"), entry.get("timestamp", ""),
            ).to_dict()
        ]
    if entry_type == "branch_summary" and entry.get("summary"):
        return [create_branch_summary_message(entry["summary"], entry.get("fromId", ""), entry.get("timestamp", "")).to_dict()]
    if entry_type == "compaction":
        summary = create_compaction_summary_message(
            entry.get("summary", ""), entry.get("tokensBefore", 0), entry.get("timestamp", "")
        ).to_dict()
        return [entry["systemMessage"], summary] if entry.get("systemMessage") else [summary]
    return []


def build_context_entries(entries: list, leaf_id=None, by_id: Optional[dict] = None) -> list:
    """Port of buildContextEntries: compaction-aware active entry list."""
    path = _build_session_path(entries, leaf_id, by_id)
    compaction = None
    for entry in path:
        if entry.get("type") == "compaction":
            compaction = entry
    if not compaction:
        return path
    compaction_idx = next((i for i, e in enumerate(path) if e.get("id") == compaction.get("id")), -1)
    if compaction_idx < 0:
        return path
    context_entries = [compaction]
    found_first_kept = False
    for i in range(compaction_idx):
        entry = path[i]
        if entry.get("id") == compaction.get("firstKeptEntryId"):
            found_first_kept = True
        if found_first_kept and not (entry.get("type") == "message" and (entry.get("message") or {}).get("role") == "system"):
            context_entries.append(entry)
    for i in range(compaction_idx + 1, len(path)):
        context_entries.append(path[i])
    return context_entries


def project_context_entry(entry: dict, edit) -> list:
    messages = session_entry_to_context_messages(entry)
    if edit is None:
        return messages
    replacement = edit.get("replacement")
    if replacement is None:
        return []
    result = []
    for message in messages:
        role = message.get("role")
        if role not in ("user", "assistant", "toolResult", "custom"):
            result.append(message)
            continue
        content = replacement.get("content")
        if role in ("assistant", "toolResult") and isinstance(content, str):
            content = [{"type": "text", "text": content}]
        result.append({**message, "content": content})
    return result


def build_session_projection(entries: list, leaf_id=None, by_id: Optional[dict] = None) -> dict:
    path = _build_session_path(entries, leaf_id, by_id)
    settings = _get_session_context_settings(path)
    context_entries = build_context_entries(entries, leaf_id, by_id)
    edits = {}
    for entry in context_entries:
        if entry.get("type") == "context_edit":
            edits[entry.get("targetId")] = entry
    projected_entries = []
    for index, source_entry in enumerate(context_entries):
        if source_entry.get("type") == "compaction" and index > 0:
            messages = []
        else:
            messages = project_context_entry(source_entry, edits.get(source_entry.get("id")))
        projected_entries.append({"sourceEntry": source_entry, "messages": messages})
    messages = [m for pe in projected_entries for m in pe["messages"]]
    return {
        "entries": projected_entries,
        "messages": messages,
        "thinkingLevel": settings["thinkingLevel"],
        "model": settings["model"],
    }


def build_session_context(entries: list, leaf_id=None, by_id: Optional[dict] = None) -> dict:
    projection = build_session_projection(entries, leaf_id, by_id)
    return {
        "messages": projection["messages"],
        "thinkingLevel": projection["thinkingLevel"],
        "model": projection["model"],
    }


def _default_session_dir_path(cwd: str, agent_dir: Optional[str] = None) -> str:
    resolved_cwd = resolve_path(cwd)
    resolved_agent_dir = resolve_path(agent_dir if agent_dir is not None else get_agent_dir())
    safe_path = "--" + re.sub(r"[/\\:]", "-", re.sub(r"^[/\\]", "", resolved_cwd)) + "--"
    return os.path.join(resolved_agent_dir, "sessions", safe_path)


def get_default_session_dir(cwd: str, agent_dir: Optional[str] = None) -> str:
    session_dir = _default_session_dir_path(cwd, agent_dir)
    os.makedirs(session_dir, exist_ok=True)
    return session_dir


def load_entries_from_file(file_path: str) -> list:
    resolved = normalize_path(file_path)
    if not os.path.exists(resolved):
        return []
    entries = []
    pending = ""
    with open(resolved, "r", encoding="utf-8") as f:
        for line in f:
            pending_line = pending + line
            if pending_line.endswith("\n"):
                stripped = pending_line[:-1]
                try:
                    entries.append(json.loads(stripped))
                except json.JSONDecodeError:
                    pass
                pending = ""
            else:
                pending = pending_line
    if pending:
        try:
            entries.append(json.loads(pending))
        except json.JSONDecodeError:
            pass
        with open(resolved, "a", encoding="utf-8") as f:
            f.write("\n")
    if not entries:
        return entries
    header = entries[0]
    if header.get("type") != "session" or not isinstance(header.get("id"), str):
        return []
    return entries


def _read_session_header(file_path: str):
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            for line in f:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if entry.get("type") != "session" or not isinstance(entry.get("id"), str):
                    return None
                return entry
    except OSError:
        return None
    return None


def _session_header_cwd(header) -> Optional[str]:
    cwd = (header or {}).get("cwd")
    return cwd if isinstance(cwd, str) else None


def _session_cwd_matches(cwd, resolved_cwd: str) -> bool:
    return cwd is not None and cwd != "" and paths_equal(resolve_path(cwd), resolved_cwd)


def find_most_recent_session(session_dir: str, cwd: Optional[str] = None):
    resolved_session_dir = normalize_path(session_dir)
    resolved_cwd = resolve_path(cwd) if cwd else None
    try:
        files = []
        for file_name in os.listdir(resolved_session_dir):
            if file_name.endswith(".jsonl"):
                path = os.path.join(resolved_session_dir, file_name)
                files.append((path, os.stat(path).st_mtime))
        files.sort(key=lambda item: -item[1])
        for path, _ in files:
            header = _read_session_header(path)
            if header and (not resolved_cwd or _session_cwd_matches(_session_header_cwd(header), resolved_cwd)):
                return path
        return None
    except OSError:
        return None


def _extract_text_content(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    return " ".join(block.get("text", "") for block in content if block.get("type") == "text")


def _message_activity_time(entry: dict):
    message = entry.get("message") or {}
    if not isinstance(message.get("content", None), (str, list)) or "content" not in message:
        return None
    role = message.get("role")
    if role not in ("user", "assistant"):
        return None
    msg_timestamp = message.get("timestamp")
    if isinstance(msg_timestamp, (int, float)):
        return msg_timestamp
    try:
        return int(datetime.fromisoformat(entry.get("timestamp", "").replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None


def build_session_info(file_path: str):
    try:
        stats = os.stat(file_path)
        header = None
        message_count = 0
        first_message = ""
        all_messages = []
        name = None
        last_activity_time = None
        with open(file_path, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if header is None:
                    if entry.get("type") != "session":
                        return None
                    header = entry
                    continue
                if entry.get("type") == "session_info":
                    entry_name = (entry.get("name") or "").strip()
                    name = entry_name or None
                if entry.get("type") != "message":
                    continue
                message_count += 1
                activity_time = _message_activity_time(entry)
                if isinstance(activity_time, (int, float)):
                    last_activity_time = max(last_activity_time or 0, activity_time)
                message = entry.get("message") or {}
                if "content" not in message:
                    continue
                role = message.get("role")
                if role not in ("user", "assistant"):
                    continue
                text_content = _extract_text_content(message)
                if not text_content:
                    continue
                all_messages.append(text_content)
                if not first_message and role == "user":
                    first_message = text_content
        if header is None:
            return None
        cwd = header.get("cwd") if isinstance(header.get("cwd"), str) else ""
        header_time = None
        try:
            header_time = datetime.fromisoformat(header.get("timestamp", "").replace("Z", "+00:00")).timestamp()
        except (ValueError, AttributeError):
            pass
        if isinstance(last_activity_time, (int, float)) and last_activity_time > 0:
            modified = datetime.fromtimestamp(last_activity_time / 1000, tz=timezone.utc)
        elif header_time is not None:
            modified = datetime.fromtimestamp(header_time, tz=timezone.utc)
        else:
            modified = datetime.fromtimestamp(stats.st_mtime, tz=timezone.utc)
        try:
            created = datetime.fromisoformat(header.get("timestamp", "").replace("Z", "+00:00"))
        except (ValueError, AttributeError):
            created = datetime.fromtimestamp(stats.st_ctime, tz=timezone.utc)
        return {
            "path": file_path,
            "id": header.get("id"),
            "cwd": cwd,
            "name": name,
            "parentSessionPath": header.get("parentSession"),
            "created": created,
            "modified": modified,
            "messageCount": message_count,
            "firstMessage": first_message or "(no messages)",
            "allMessagesText": " ".join(all_messages),
        }
    except OSError:
        return None


def list_sessions_from_dir(directory: str, on_progress=None):
    if not os.path.exists(directory):
        return []
    try:
        files = sorted(
            (f for f in os.listdir(directory) if f.endswith(".jsonl")),
            key=lambda f: f,
            reverse=True,
        )
        results = [build_session_info(os.path.join(directory, f)) for f in files]
        return [r for r in results if r is not None]
    except OSError:
        return []


def _sort_session_infos(sessions: list) -> list:
    return sorted(sessions, key=lambda s: s["modified"], reverse=True)


class SessionManager:
    """Port of SessionManager: append-only session trees persisted as JSONL."""

    def __init__(
        self,
        cwd: str,
        custom_session_dir=None,
        session_file=None,
        persist: bool = True,
        new_session_options=None,
        preloaded_file_entries=None,
    ):
        self.cwd = resolve_path(cwd)
        default_session_dir = _default_session_dir_path(self.cwd)
        self.custom_session_dir = (
            normalize_path(custom_session_dir)
            if custom_session_dir and not paths_equal(custom_session_dir, default_session_dir)
            else None
        )
        self.session_dir = (self.custom_session_dir or default_session_dir) if persist else ""
        self.persist = persist
        self.flushed = False
        self.file_entries: list = []
        self.by_id: dict = {}
        self.labels_by_id: dict = {}
        self.label_timestamps_by_id: dict = {}
        self.leaf_id = None
        self.session_id = ""
        self.session_file = None

        if session_file:
            self._set_session_file(session_file, preloaded_file_entries)
        elif preloaded_file_entries:
            self._load_entries(preloaded_file_entries, new_session_options)
        else:
            self.new_session(new_session_options)

    # -- construction helpers

    def _set_session_file(self, session_file: str, preloaded_file_entries=None) -> None:
        self.session_file = resolve_path(session_file)
        if os.path.exists(self.session_file):
            entries = preloaded_file_entries if preloaded_file_entries is not None else load_entries_from_file(self.session_file)
            if len(entries) == 0:
                explicit_path = self.session_file
                if os.stat(explicit_path).st_size > 0:
                    raise ValueError(f"Session file is not a valid {APP_NAME} session: {explicit_path}")
                self.new_session()
                self.session_file = explicit_path
                self._rewrite_file()
                self.flushed = True
                return
            self._load_entries(entries)
            self.flushed = True
        else:
            explicit_path = self.session_file
            self.new_session()
            self.session_file = explicit_path

    def new_session(self, options=None):
        options = options or {}
        if options.get("id") is not None:
            assert_valid_session_id(options["id"])
        self.session_id = options.get("id") or create_session_id()
        ts_ms = now_ms()
        timestamp = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{ts_ms % 1000:03d}Z"
        header = {
            "type": "session",
            "version": CURRENT_SESSION_VERSION,
            "id": self.session_id,
            "timestamp": timestamp,
            "cwd": self.cwd,
        }
        if options.get("parentSession") is not None:
            header["parentSession"] = options["parentSession"]
        self.file_entries = [header]
        self.by_id.clear()
        self.labels_by_id.clear()
        self.label_timestamps_by_id.clear()
        self.leaf_id = None
        self.flushed = False
        if self.persist:
            file_timestamp = timestamp.replace(":", "-").replace(".", "-")
            self.session_file = os.path.join(self.get_session_dir(), f"{file_timestamp}_{self.session_id}.jsonl")
        return self.session_file

    def _load_entries(self, entries: list, options=None) -> None:
        header = next((e for e in entries if e.get("type") == "session"), None)
        if header:
            self.file_entries = entries
            self.session_id = header["id"]
            if migrate_to_current_version(self.file_entries):
                self._rewrite_file()
        else:
            self.new_session(options)
            self.file_entries = self.file_entries + entries
        self._build_index()

    def _build_index(self) -> None:
        self.by_id.clear()
        self.labels_by_id.clear()
        self.label_timestamps_by_id.clear()
        self.leaf_id = None
        for entry in self.file_entries:
            if entry.get("type") == "session":
                continue
            self.by_id[entry["id"]] = entry
            self.leaf_id = entry["id"]
            if entry.get("type") == "label":
                if entry.get("label"):
                    self.labels_by_id[entry["targetId"]] = entry["label"]
                    self.label_timestamps_by_id[entry["targetId"]] = entry["timestamp"]
                else:
                    self.labels_by_id.pop(entry["targetId"], None)
                    self.label_timestamps_by_id.pop(entry["targetId"], None)

    def _rewrite_file(self) -> None:
        if not self.persist or not self.session_file:
            return
        os.makedirs(os.path.dirname(self.session_file), exist_ok=True)
        with open(self.session_file, "w", encoding="utf-8") as f:
            for entry in self.file_entries:
                f.write(json.dumps(entry, separators=(",", ":"), ensure_ascii=False) + "\n")

    # -- basic accessors

    def is_persisted(self) -> bool:
        return self.persist

    def get_cwd(self) -> str:
        return self.cwd

    def get_session_dir(self) -> str:
        return self.session_dir

    def get_custom_session_dir(self):
        return self.custom_session_dir

    def uses_default_session_dir(self) -> bool:
        return self.custom_session_dir is None

    def get_session_id(self) -> str:
        return self.session_id

    def get_session_file(self):
        return self.session_file

    def _has_conversation(self) -> bool:
        return any(
            e.get("type") == "message" and (e.get("message") or {}).get("role") in ("user", "assistant")
            for e in self.file_entries
        )

    def _persist(self, entry: dict) -> None:
        if not self.persist or not self.session_file:
            return
        if not self.flushed:
            if not self._has_conversation():
                return
            os.makedirs(os.path.dirname(self.session_file), exist_ok=True)
            # Serialize everything before creating the file: a serialization failure
            # must not leave an empty file behind that later open("x") calls reject.
            payload = "".join(
                json.dumps(e, separators=(",", ":"), ensure_ascii=False) + "\n" for e in self.file_entries
            )
            with open(self.session_file, "x", encoding="utf-8") as f:
                f.write(payload)
            self.flushed = True
        else:
            with open(self.session_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, separators=(",", ":"), ensure_ascii=False) + "\n")

    def _append_entry(self, entry: dict) -> None:
        previous_leaf_id = self.leaf_id
        self.file_entries.append(entry)
        self.by_id[entry["id"]] = entry
        self.leaf_id = entry["id"]
        try:
            self._persist(entry)
        except Exception:
            self.file_entries.pop()
            self.by_id.pop(entry["id"], None)
            self.leaf_id = previous_leaf_id
            raise

    def _new_entry_id(self) -> str:
        return _generate_id(self.by_id)

    def _now_iso(self) -> str:
        ts_ms = now_ms()
        return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{ts_ms % 1000:03d}Z"

    # -- appends

    def append_message(self, message) -> str:
        entry = {
            "type": "message",
            "id": self._new_entry_id(),
            "parentId": self.leaf_id,
            "timestamp": self._now_iso(),
            "message": _message_to_dict(message),
        }
        self._append_entry(entry)
        return entry["id"]

    def append_thinking_level_change(self, thinking_level: str) -> str:
        entry = {
            "type": "thinking_level_change",
            "id": self._new_entry_id(),
            "parentId": self.leaf_id,
            "timestamp": self._now_iso(),
            "thinkingLevel": thinking_level,
        }
        self._append_entry(entry)
        return entry["id"]

    def append_model_change(self, provider: str, model_id: str) -> str:
        entry = {
            "type": "model_change",
            "id": self._new_entry_id(),
            "parentId": self.leaf_id,
            "timestamp": self._now_iso(),
            "provider": provider,
            "modelId": model_id,
        }
        self._append_entry(entry)
        return entry["id"]

    def append_usage(self, kind: str, provider: str, model: str, usage, note=None) -> dict:
        entry = {
            "type": "usage",
            "id": self._new_entry_id(),
            "parentId": self.leaf_id,
            "timestamp": self._now_iso(),
            "kind": kind,
            "provider": provider,
            "model": model,
            "usage": usage.to_dict() if hasattr(usage, "to_dict") else usage,
        }
        if note:
            entry["note"] = note
        self._append_entry(entry)
        return entry

    def append_compaction(self, summary: str, first_kept_entry_id, tokens_before: int, details=None, from_hook=None, usage=None) -> str:
        timestamp = self._now_iso()
        system_message = get_current_system_message(build_session_projection(self.get_entries(), self.leaf_id, self.by_id)["messages"])
        entry_id = self._new_entry_id()
        entry = {
            "type": "compaction",
            "id": entry_id,
            "parentId": self.leaf_id,
            "timestamp": timestamp,
            "summary": summary,
            "firstKeptEntryId": first_kept_entry_id if first_kept_entry_id is not None else entry_id,
            "tokensBefore": tokens_before,
        }
        if details is not None:
            entry["details"] = details
        if usage is not None:
            entry["usage"] = usage.to_dict() if hasattr(usage, "to_dict") else usage
        if from_hook:
            entry["fromHook"] = True
        if system_message:
            sm = dict(system_message) if isinstance(system_message, dict) else system_message.to_dict()
            sm["timestamp"] = _iso_to_ms(timestamp)
            entry["systemMessage"] = sm
        self.file_entries.append(entry)
        self.by_id[entry["id"]] = entry
        self.leaf_id = entry["id"]
        try:
            self._persist(entry)
        except Exception:
            self.file_entries.pop()
            self.by_id.pop(entry["id"], None)
            raise
        return entry["id"]

    def append_custom_entry(self, custom_type: str, data=None) -> str:
        entry = {
            "type": "custom",
            "id": self._new_entry_id(),
            "parentId": self.leaf_id,
            "timestamp": self._now_iso(),
            "customType": custom_type,
        }
        if data is not None:
            entry["data"] = data
        self._append_entry(entry)
        return entry["id"]

    def append_session_info(self, name: str) -> str:
        sanitized = re.sub(r"[\r\n]+", " ", name).strip()
        entry = {
            "type": "session_info",
            "id": self._new_entry_id(),
            "parentId": self.leaf_id,
            "timestamp": self._now_iso(),
            "name": sanitized,
        }
        self._append_entry(entry)
        return entry["id"]

    def get_session_name(self):
        for entry in reversed(self.file_entries):
            if entry.get("type") == "session_info":
                name = (entry.get("name") or "").strip()
                return name or None
        return None

    def append_custom_message_entry(self, custom_type: str, content, display: bool, details=None) -> str:
        entry = {
            "type": "custom_message",
            "id": self._new_entry_id(),
            "parentId": self.leaf_id,
            "timestamp": self._now_iso(),
            "customType": custom_type,
            "content": content,
            "display": display,
        }
        if details is not None:
            entry["details"] = details
        self._append_entry(entry)
        return entry["id"]

    def append_context_edit(self, target_id: str, replacement) -> str:
        if replacement is not None and (
            not isinstance(replacement, dict) or "content" not in replacement
            or not (isinstance(replacement["content"], str) or isinstance(replacement["content"], list))
        ):
            raise ValueError("Context edit replacement must be null or contain string/array content")
        target = self.by_id.get(target_id)
        if not target:
            raise ValueError(f"Entry {target_id} not found")
        if not any(e.get("id") == target_id for e in self.get_branch()):
            raise ValueError(f"Entry {target_id} is not on the active branch")
        target_type = target.get("type")
        editable = target_type == "custom_message" or (
            target_type == "message"
            and (target.get("message") or {}).get("role") in ("user", "assistant", "toolResult")
        )
        if not editable:
            raise ValueError(f"Entry {target_id} does not contribute editable model content")
        target_role = (target.get("message") or {}).get("role") if target_type == "message" else "custom"
        normalized_replacement = replacement
        if (
            replacement is not None
            and target_role in ("assistant", "toolResult")
            and isinstance(replacement.get("content"), str)
        ):
            normalized_replacement = {"content": [{"type": "text", "text": replacement["content"]}]}
        entry = {
            "type": "context_edit",
            "id": self._new_entry_id(),
            "parentId": self.leaf_id,
            "timestamp": self._now_iso(),
            "targetId": target_id,
            "replacement": normalized_replacement,
        }
        self._append_entry(entry)
        return entry["id"]

    # -- tree traversal

    def get_leaf_id(self):
        return self.leaf_id
    def set_leaf(self, entry_id: str) -> None:
        # Branch navigation: make an existing entry the active leaf.
        if entry_id in self.by_id:
            self.leaf_id = entry_id

    def get_leaf_entry(self):
        return self.by_id.get(self.leaf_id) if self.leaf_id else None

    def get_entry(self, entry_id):
        return self.by_id.get(entry_id)

    def get_children(self, parent_id: str) -> list:
        return [e for e in self.by_id.values() if e.get("parentId") == parent_id]

    def get_label(self, entry_id):
        return self.labels_by_id.get(entry_id)

    def append_label_change(self, target_id: str, label):
        if target_id not in self.by_id:
            raise ValueError(f"Entry {target_id} not found")
        entry = {
            "type": "label",
            "id": self._new_entry_id(),
            "parentId": self.leaf_id,
            "timestamp": self._now_iso(),
            "targetId": target_id,
            "label": label,
        }
        self._append_entry(entry)
        if label:
            self.labels_by_id[target_id] = label
            self.label_timestamps_by_id[target_id] = entry["timestamp"]
        else:
            self.labels_by_id.pop(target_id, None)
            self.label_timestamps_by_id.pop(target_id, None)
        return entry["id"]

    def get_branch(self, from_id=None) -> list:
        path = []
        start_id = from_id if from_id is not None else self.leaf_id
        current = self.by_id.get(start_id) if start_id else None
        while current:
            path.append(current)
            parent_id = current.get("parentId")
            current = self.by_id.get(parent_id) if parent_id else None
        path.reverse()
        return path

    def build_context_entries(self) -> list:
        return build_context_entries(self.get_entries(), self.leaf_id, self.by_id)

    def build_session_projection(self) -> dict:
        return build_session_projection(self.get_entries(), self.leaf_id, self.by_id)

    def build_session_context(self) -> dict:
        projection = self.build_session_projection()
        return {
            "messages": projection["messages"],
            "thinkingLevel": projection["thinkingLevel"],
            "model": projection["model"],
        }

    def get_header(self):
        return next((e for e in self.file_entries if e.get("type") == "session"), None)

    def get_entry_count(self) -> int:
        return len(self.by_id)

    def get_entries(self) -> list:
        return [e for e in self.file_entries if e.get("type") != "session"]

    def get_tree(self) -> list:
        entries = self.get_entries()
        node_map = {}
        roots = []
        for entry in entries:
            node_map[entry["id"]] = {
                "entry": entry,
                "children": [],
                "label": self.labels_by_id.get(entry["id"]),
                "labelTimestamp": self.label_timestamps_by_id.get(entry["id"]),
            }
        for entry in entries:
            node = node_map[entry["id"]]
            parent_id = entry.get("parentId")
            if parent_id is None or parent_id == entry["id"]:
                roots.append(node)
            else:
                parent = node_map.get(parent_id)
                if parent:
                    parent["children"].append(node)
                else:
                    roots.append(node)
        stack = list(roots)
        while stack:
            node = stack.pop()
            node["children"].sort(key=lambda n: n["entry"].get("timestamp", ""))
            stack.extend(node["children"])
        return roots

    # -- branching

    def branch(self, branch_from_id: str) -> None:
        if branch_from_id not in self.by_id:
            raise ValueError(f"Entry {branch_from_id} not found")
        self.leaf_id = branch_from_id

    def reset_leaf(self) -> None:
        self.leaf_id = None

    def branch_with_summary(self, branch_from_id, summary: str, details=None, from_hook=None, usage=None) -> str:
        if branch_from_id is not None and branch_from_id not in self.by_id:
            raise ValueError(f"Entry {branch_from_id} not found")
        from_id = self.leaf_id or "root"
        self.leaf_id = branch_from_id
        entry = {
            "type": "branch_summary",
            "id": self._new_entry_id(),
            "parentId": branch_from_id,
            "timestamp": self._now_iso(),
            "fromId": from_id,
            "summary": summary,
        }
        if details is not None:
            entry["details"] = details
        if usage is not None:
            entry["usage"] = usage.to_dict() if hasattr(usage, "to_dict") else usage
        if from_hook:
            entry["fromHook"] = True
        self._append_entry(entry)
        return entry["id"]

    def create_branched_session(self, leaf_id: str):
        previous_session_file = self.session_file
        path = self.get_branch(leaf_id)
        if not path:
            raise ValueError(f"Entry {leaf_id} not found")

        path_without_labels = []
        replacement_by_label_id = {}
        pending_label_ids = []
        path_parent_id = None
        for entry in path:
            if entry.get("type") == "label":
                pending_label_ids.append(entry["id"])
                continue
            for label_id in pending_label_ids:
                replacement_by_label_id[label_id] = entry["id"]
            pending_label_ids = []
            copy = dict(entry)
            copy["parentId"] = path_parent_id
            if entry.get("type") == "compaction":
                if entry.get("firstKeptEntryId") == entry["id"]:
                    copy["firstKeptEntryId"] = entry["id"]
                else:
                    copy["firstKeptEntryId"] = replacement_by_label_id.get(entry.get("firstKeptEntryId"), entry.get("firstKeptEntryId"))
            path_without_labels.append(copy)
            path_parent_id = entry["id"]

        new_session_id = create_session_id()
        timestamp = self._now_iso()
        file_timestamp = timestamp.replace(":", "-").replace(".", "-")
        new_session_file = os.path.join(self.get_session_dir(), f"{file_timestamp}_{new_session_id}.jsonl")

        header = {
            "type": "session",
            "version": CURRENT_SESSION_VERSION,
            "id": new_session_id,
            "timestamp": timestamp,
            "cwd": self.cwd,
        }
        if self.persist and previous_session_file:
            header["parentSession"] = previous_session_file

        path_entry_ids = {e["id"] for e in path_without_labels}
        labels_to_write = []
        for target_id, label in self.labels_by_id.items():
            if target_id in path_entry_ids:
                labels_to_write.append({"targetId": target_id, "label": label, "timestamp": self.label_timestamps_by_id.get(target_id)})

        if self.persist:
            last_entry_id = path_without_labels[-1]["id"] if path_without_labels else None
            parent_id = last_entry_id
            label_entries = []
            for item in labels_to_write:
                label_entry = {
                    "type": "label",
                    "id": _generate_id(path_entry_ids),
                    "parentId": parent_id,
                    "timestamp": item["timestamp"],
                    "targetId": item["targetId"],
                    "label": item["label"],
                }
                path_entry_ids.add(label_entry["id"])
                label_entries.append(label_entry)
                parent_id = label_entry["id"]
            self.file_entries = [header, *path_without_labels, *label_entries]
            self.session_id = new_session_id
            self.session_file = new_session_file
            self._build_index()
            if self._has_conversation():
                self._rewrite_file()
                self.flushed = True
            else:
                self.flushed = False
            return new_session_file

        label_entries = []
        parent_id = path_without_labels[-1]["id"] if path_without_labels else None
        for item in labels_to_write:
            label_entry = {
                "type": "label",
                "id": _generate_id(set(path_entry_ids) | {e["id"] for e in label_entries}),
                "parentId": parent_id,
                "timestamp": item["timestamp"],
                "targetId": item["targetId"],
                "label": item["label"],
            }
            label_entries.append(label_entry)
            parent_id = label_entry["id"]
        self.file_entries = [header, *path_without_labels, *label_entries]
        self.session_id = new_session_id
        self._build_index()
        return None

    # -- static constructors

    @staticmethod
    def create(cwd: str, session_dir=None, options=None) -> "SessionManager":
        return SessionManager(cwd, session_dir, None, True, options)

    @staticmethod
    def open(path: str, session_dir=None, cwd_override=None) -> "SessionManager":
        resolved_path = resolve_path(path)
        header = None
        preloaded = None
        if cwd_override is None and os.path.exists(resolved_path):
            header = _read_session_header(resolved_path)
        cwd = cwd_override or (_session_header_cwd(header) if header else None) or os.getcwd()
        return SessionManager(cwd, session_dir, resolved_path, True, None, preloaded)

    @staticmethod
    def continue_recent(cwd: str, session_dir=None) -> "SessionManager":
        directory = normalize_path(session_dir) if session_dir else get_default_session_dir(cwd)
        filter_cwd = session_dir is not None and not paths_equal(directory, _default_session_dir_path(cwd))
        most_recent = find_most_recent_session(directory, cwd if filter_cwd else None)
        if most_recent:
            return SessionManager(cwd, session_dir, most_recent, True)
        return SessionManager(cwd, session_dir, None, True)

    @staticmethod
    def in_memory(cwd: str = None, options=None, entries=None) -> "SessionManager":
        return SessionManager(cwd or os.getcwd(), None, None, False, options, entries)

    @staticmethod
    def fork_from(source_path: str, target_cwd: str, session_dir=None, options=None) -> "SessionManager":
        resolved_source = resolve_path(source_path)
        resolved_target = resolve_path(target_cwd)
        source_entries = load_entries_from_file(resolved_source)
        if not source_entries:
            raise ValueError(f"Cannot fork: source session file is empty or invalid: {resolved_source}")
        source_header = next((e for e in source_entries if e.get("type") == "session"), None)
        if not source_header:
            raise ValueError(f"Cannot fork: source session has no header: {resolved_source}")
        directory = normalize_path(session_dir) if session_dir else get_default_session_dir(resolved_target)
        os.makedirs(directory, exist_ok=True)
        options = options or {}
        if options.get("id") is not None:
            assert_valid_session_id(options["id"])
        new_session_id = options.get("id") or create_session_id()
        timestamp = SessionManager._static_now_iso()
        file_timestamp = timestamp.replace(":", "-").replace(".", "-")
        new_session_file = os.path.join(directory, f"{file_timestamp}_{new_session_id}.jsonl")
        new_header = {
            "type": "session",
            "version": CURRENT_SESSION_VERSION,
            "id": new_session_id,
            "timestamp": timestamp,
            "cwd": resolved_target,
            "parentSession": resolved_source,
        }
        with open(new_session_file, "x", encoding="utf-8") as f:
            f.write(json.dumps(new_header, separators=(",", ":"), ensure_ascii=False) + "\n")
            for entry in source_entries:
                if entry.get("type") != "session":
                    f.write(json.dumps(entry, separators=(",", ":"), ensure_ascii=False) + "\n")
        return SessionManager(resolved_target, session_dir, new_session_file, True)

    @staticmethod
    def _static_now_iso() -> str:
        ts_ms = now_ms()
        return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{ts_ms % 1000:03d}Z"

    @staticmethod
    def find_by_id(cwd: str, session_id: str, session_dir=None):
        directory = normalize_path(session_dir) if session_dir else get_default_session_dir(cwd)
        filter_cwd = session_dir is not None and not paths_equal(directory, _default_session_dir_path(cwd))
        resolved_cwd = resolve_path(cwd)
        try:
            for file_name in os.listdir(directory):
                if not file_name.endswith(".jsonl"):
                    continue
                path = os.path.join(directory, file_name)
                header = _read_session_header(path)
                if not header or header.get("id") != session_id:
                    continue
                if filter_cwd and not _session_cwd_matches(_session_header_cwd(header), resolved_cwd):
                    continue
                return path
        except OSError:
            pass
        return None

    @staticmethod
    def list(cwd: str, session_dir=None):
        directory = normalize_path(session_dir) if session_dir else get_default_session_dir(cwd)
        filter_cwd = session_dir is not None and not paths_equal(directory, _default_session_dir_path(cwd))
        resolved_cwd = resolve_path(cwd)
        sessions = [
            s for s in list_sessions_from_dir(directory)
            if not filter_cwd or _session_cwd_matches(s["cwd"], resolved_cwd)
        ]
        return _sort_session_infos(sessions)

    @staticmethod
    def list_all(session_dir=None):
        custom_session_dir = normalize_path(session_dir) if isinstance(session_dir, str) else None
        if custom_session_dir:
            return _sort_session_infos(list_sessions_from_dir(custom_session_dir))
        sessions_dir = get_sessions_dir()
        try:
            if not os.path.exists(sessions_dir):
                return []
            all_files = []
            for entry in os.scandir(sessions_dir):
                if entry.is_dir() or entry.is_symlink():
                    try:
                        all_files.extend(
                            os.path.join(entry.path, f) for f in os.listdir(entry.path) if f.endswith(".jsonl")
                        )
                    except OSError:
                        pass
            candidates = []
            for path in all_files:
                try:
                    candidates.append((path, os.stat(path).st_mtime))
                except OSError:
                    candidates.append((path, 0))
            candidates.sort(key=lambda item: (-item[1], os.path.basename(item[0])), reverse=False)
            candidates.sort(key=lambda item: item[1], reverse=True)
            results = [build_session_info(path) for path, _ in candidates]
            return _sort_session_infos([r for r in results if r is not None])
        except OSError:
            return []


def _iso_to_ms(timestamp: str) -> int:
    try:
        return int(datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return 0