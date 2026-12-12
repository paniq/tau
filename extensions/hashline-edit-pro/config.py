"""Port of src/config.ts — the extension's own config (JSON in its state dir)."""

from __future__ import annotations

import json
import os
import threading

from .paths import config_path, config_dir
from .fs_write import write_atomic
from .utils import io_error_code

AUTO_READ_ALL_MODES = ["off", "outline", "full"]
AUTO_READ_WRITE_MODES = ["full", "summary", "off"]
READ_ON_DISABLED_MODELS = ["remove", "vanilla"]

DEFAULT_DIFF_CONTEXT_LINES = 1
MIN_DIFF_CONTEXT_LINES = 0
MAX_DIFF_CONTEXT_LINES = 10
DEFAULT_UNDO_RETENTION_DAYS = 30
MIN_UNDO_RETENTION_DAYS = 0
MAX_UNDO_RETENTION_DAYS = 3650

DEFAULT_CONFIG = {
    "autoRead": True,
    "autoReadWrite": "full",
    "anchorGrepEnabled": True,
    "copyMoveEnabled": True,
    "replaceMatchEnabled": True,
    "outlineEnabled": False,
    "autoReadAll": "off",
    "autoReadAllRequireGit": True,
    "autoReadAllIgnore": [],
    "requirePath": False,
    "strictInput": False,
    "diffContextLines": DEFAULT_DIFF_CONTEXT_LINES,
    "disableOnModels": [],
    "readOnDisabledModels": "vanilla",
    "undoRetentionDays": DEFAULT_UNDO_RETENTION_DAYS,
}

_config_lock = threading.RLock()


def _parse_auto_read_all_mode(value):
    if value in ("off", "outline", "full"):
        return value
    if value == "outline(git)":
        return "outline"
    if value == "git":
        return "full"
    if value == "on" or value is True:
        return "full"
    if value is False:
        return "off"
    return DEFAULT_CONFIG["autoReadAll"]


def _parse_auto_read_write_mode(value, legacy_auto_read):
    if value in ("full", "summary", "off"):
        return value
    if value == "on" or value is True:
        return "full"
    if value is False:
        return "off"
    if legacy_auto_read is False:
        return "off"
    return DEFAULT_CONFIG["autoReadWrite"]


def _parse_auto_read_all_require_git(value, legacy_mode):
    if isinstance(value, bool):
        return value
    if legacy_mode in ("git", "outline(git)"):
        return True
    if legacy_mode in ("full", "outline", "on", True):
        return False
    return DEFAULT_CONFIG["autoReadAllRequireGit"]


def _parse_read_on_disabled_models(value, legacy):
    if value in ("remove", "vanilla"):
        return value
    if isinstance(legacy, bool):
        return "remove" if legacy else "vanilla"
    return DEFAULT_CONFIG["readOnDisabledModels"]


def normalize_auto_read_all_ignore_entry(entry: str) -> str:
    entry = entry.strip().replace("\\", "/")
    while entry.startswith("/"):
        entry = entry[1:]
    while entry.endswith("/"):
        entry = entry[:-1]
    while "//" in entry:
        entry = entry.replace("//", "/")
    return entry


def _parse_string_list(value, normalize):
    if isinstance(value, str):
        raw = value.split(",")
    elif isinstance(value, list):
        raw = value
    else:
        raw = []
    seen = set()
    out = []
    for item in raw:
        if not isinstance(item, str):
            continue
        cleaned = normalize(item)
        if not cleaned:
            continue
        lower = cleaned.lower()
        if lower in seen:
            continue
        seen.add(lower)
        out.append(cleaned)
    return out


def parse_auto_read_all_ignore(value):
    return _parse_string_list(value, normalize_auto_read_all_ignore_entry)


def parse_disable_on_models(value):
    return _parse_string_list(value, lambda entry: entry.strip())


def normalize_diff_context_lines(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return DEFAULT_DIFF_CONTEXT_LINES
    floored = int(value // 1)
    return max(MIN_DIFF_CONTEXT_LINES, min(MAX_DIFF_CONTEXT_LINES, floored))


def normalize_undo_retention_days(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return DEFAULT_UNDO_RETENTION_DAYS
    floored = int(value // 1)
    return max(MIN_UNDO_RETENTION_DAYS, min(MAX_UNDO_RETENTION_DAYS, floored))


def _parse_config(content: str) -> dict:
    parsed = json.loads(content)
    if not isinstance(parsed, dict) or ("autoRead" in parsed and not isinstance(parsed["autoRead"], bool)):
        raise ValueError("config.json must be an object with a boolean autoRead field")
    auto_read = parsed.get("autoRead")
    auto_read_all = parsed.get("autoReadAll")
    return {
        "autoRead": auto_read if isinstance(auto_read, bool) else DEFAULT_CONFIG["autoRead"],
        "autoReadWrite": _parse_auto_read_write_mode(parsed.get("autoReadWrite"), auto_read),
        "anchorGrepEnabled": _bool_or(parsed.get("anchorGrepEnabled"), DEFAULT_CONFIG["anchorGrepEnabled"]),
        "copyMoveEnabled": _bool_or(parsed.get("copyMoveEnabled"), DEFAULT_CONFIG["copyMoveEnabled"]),
        "replaceMatchEnabled": _bool_or(parsed.get("replaceMatchEnabled"), DEFAULT_CONFIG["replaceMatchEnabled"]),
        "outlineEnabled": _bool_or(parsed.get("outlineEnabled"), DEFAULT_CONFIG["outlineEnabled"]),
        "autoReadAll": _parse_auto_read_all_mode(auto_read_all),
        "autoReadAllRequireGit": _parse_auto_read_all_require_git(parsed.get("autoReadAllRequireGit"), auto_read_all),
        "requirePath": _bool_or(parsed.get("requirePath"), DEFAULT_CONFIG["requirePath"]),
        "strictInput": _bool_or(parsed.get("strictInput"), DEFAULT_CONFIG["strictInput"]),
        "diffContextLines": normalize_diff_context_lines(parsed.get("diffContextLines")),
        "autoReadAllIgnore": parse_auto_read_all_ignore(parsed.get("autoReadAllIgnore")),
        "disableOnModels": parse_disable_on_models(parsed.get("disableOnModels")),
        "readOnDisabledModels": _parse_read_on_disabled_models(parsed.get("readOnDisabledModels"), parsed.get("disableReadOnModels")),
        "undoRetentionDays": normalize_undo_retention_days(parsed.get("undoRetentionDays")),
    }


def _bool_or(value, default):
    return value if isinstance(value, bool) else default


def _load_config_file():
    try:
        with open(config_path(), "r", encoding="utf-8") as f:
            content = f.read()
    except FileNotFoundError:
        return {"config": dict(DEFAULT_CONFIG), "corrupted": False}
    except OSError:
        return {"config": dict(DEFAULT_CONFIG), "corrupted": False}
    try:
        return {"config": _parse_config(content), "corrupted": False}
    except (ValueError, TypeError) as error:
        try:
            bad = config_path()
            os.replace(bad, f"{bad}.corrupt-{os.getpid()}")
        except OSError:
            pass
        return {"config": dict(DEFAULT_CONFIG), "corrupted": True}


def read_config() -> dict:
    return _load_config_file()["config"]


def read_config_with_status():
    return _load_config_file()


def write_config(config: dict) -> None:
    write_atomic(config_path(), json.dumps(config, indent=2))


def update_config(mut) -> dict:
    with _config_lock:
        config = read_config()
        mut(config)
        write_config(config)
        return config


_TOGGLE_KEYS = (
    "autoRead",
    "autoReadAllRequireGit",
    "anchorGrepEnabled",
    "copyMoveEnabled",
    "replaceMatchEnabled",
    "outlineEnabled",
    "requirePath",
    "strictInput",
)


def _toggle_flag(key: str) -> bool:
    def mut(c):
        c[key] = not (c.get(key) is True)

    config = update_config(mut)
    return config.get(key) is True


def toggle_auto_read():
    return _toggle_flag("autoRead")


def toggle_auto_read_all_require_git():
    return _toggle_flag("autoReadAllRequireGit")


def toggle_anchor_grep():
    return _toggle_flag("anchorGrepEnabled")


def toggle_copy_move():
    return _toggle_flag("copyMoveEnabled")


def toggle_replace_match():
    return _toggle_flag("replaceMatchEnabled")


def toggle_outline():
    return _toggle_flag("outlineEnabled")


def toggle_require_path():
    return _toggle_flag("requirePath")


def toggle_strict_input():
    return _toggle_flag("strictInput")


def _stepped_index(length, index, delta):
    return (index + delta) % length


def _cycle(mode_key, modes, default):
    def mut(c):
        current = c.get(mode_key) or default
        idx = modes.index(current) if current in modes else 0
        c[mode_key] = modes[_stepped_index(len(modes), idx, 1)]

    return update_config(mut)[mode_key]


def cycle_read_on_disabled_models(delta=1):
    def mut(c):
        current = c.get("readOnDisabledModels") or "vanilla"
        idx = READ_ON_DISABLED_MODELS.index(current) if current in READ_ON_DISABLED_MODELS else 0
        c["readOnDisabledModels"] = READ_ON_DISABLED_MODELS[_stepped_index(len(READ_ON_DISABLED_MODELS), idx, delta)]

    return update_config(mut)["readOnDisabledModels"]


def cycle_auto_read_all_mode(delta=1):
    def mut(c):
        current = c.get("autoReadAll") or "off"
        idx = AUTO_READ_ALL_MODES.index(current) if current in AUTO_READ_ALL_MODES else 0
        c["autoReadAll"] = AUTO_READ_ALL_MODES[_stepped_index(len(AUTO_READ_ALL_MODES), idx, delta)]

    return update_config(mut)["autoReadAll"]


def cycle_auto_read_write_mode(delta=1):
    def mut(c):
        current = c.get("autoReadWrite") or "full"
        idx = AUTO_READ_WRITE_MODES.index(current) if current in AUTO_READ_WRITE_MODES else 0
        c["autoReadWrite"] = AUTO_READ_WRITE_MODES[_stepped_index(len(AUTO_READ_WRITE_MODES), idx, delta)]

    return update_config(mut)["autoReadWrite"]


def get_diff_context_lines() -> int:
    return normalize_diff_context_lines(read_config().get("diffContextLines"))


def get_undo_retention_days() -> int:
    return normalize_undo_retention_days(read_config().get("undoRetentionDays"))


def adjust_diff_context_lines(delta: int) -> int:
    def mut(c):
        c["diffContextLines"] = normalize_diff_context_lines(normalize_diff_context_lines(c.get("diffContextLines")) + delta)

    return update_config(mut)["diffContextLines"]


def adjust_undo_retention_days(delta: int) -> int:
    def mut(c):
        c["undoRetentionDays"] = normalize_undo_retention_days(normalize_undo_retention_days(c.get("undoRetentionDays")) + delta)

    return update_config(mut)["undoRetentionDays"]


def set_auto_read_all_ignore(dirs):
    def mut(c):
        c["autoReadAllIgnore"] = parse_auto_read_all_ignore(dirs)

    return update_config(mut)["autoReadAllIgnore"]


def set_auto_read_all_ignore_from_text(text):
    return set_auto_read_all_ignore(text.split(","))


def set_disable_on_models(patterns):
    def mut(c):
        c["disableOnModels"] = parse_disable_on_models(patterns)

    return update_config(mut)["disableOnModels"]


def set_disable_on_models_from_text(text):
    return set_disable_on_models(text.split(","))
