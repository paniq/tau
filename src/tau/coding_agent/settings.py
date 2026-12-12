"""Port of core/settings-manager.ts / settings-schema.ts (local subset).

Reads ~/.tau/agent/settings.json with the original defaults.
"""

from __future__ import annotations

import json
import os
from typing import Any, Optional

from .config import get_settings_path

DEFAULTS = {
    "theme": "dark",
    "tuiMode": "fullscreen",
    "compaction": {"enabled": True},
    "hideThinkingBlock": False,
    "images": {"autoResize": True},
    "defaultProvider": None,
    "defaultModel": None,
    "quietStartup": False,
    "enableInstallTelemetry": False,
}


class SettingsManager:
    def __init__(self, path: Optional[str] = None):
        self._path = path if path is not None else get_settings_path()
        self._settings: dict = {}
        self._load()

    def _load(self) -> None:
        self._settings = dict(DEFAULTS)
        try:
            with open(self._path, "r", encoding="utf-8") as f:
                content = f.read()
            parsed = json.loads(content)
            if isinstance(parsed, dict):
                self._settings.update(parsed)
        except FileNotFoundError:
            pass
        except (OSError, json.JSONDecodeError):
            pass

    def get(self, key: str, default: Any = None):
        value = self._settings.get(key, default)
        return default if value is None else value

    @property
    def raw(self) -> dict:
        return dict(self._settings)

    def get_default_provider(self):
        return self._settings.get("defaultProvider")

    def get_default_model(self):
        return self._settings.get("defaultModel")

    def get_theme(self) -> str:
        return self._settings.get("theme") or "dark"

    def get_tui_mode(self) -> str:
        return self._settings.get("tuiMode") or "fullscreen"

    def compaction_enabled(self) -> bool:
        compaction = self._settings.get("compaction") or {}
        return bool(compaction.get("enabled", True))

    def hide_thinking_block(self) -> bool:
        return bool(self._settings.get("hideThinkingBlock", False))

    def images_auto_resize(self) -> bool:
        images = self._settings.get("images") or {}
        return bool(images.get("autoResize", True))

    def get_shell_path(self):
        return self._settings.get("shellPath")

    def set(self, key: str, value) -> None:
        self._settings[key] = value
        self.save()

    def set_nested(self, section: str, key: str, value) -> None:
        section_value = self._settings.setdefault(section, {})
        if not isinstance(section_value, dict):
            section_value = {}
            self._settings[section] = section_value
        section_value[key] = value
        self.save()

    def save(self) -> None:
        try:
            with open(self._path, "w", encoding="utf-8") as f:
                json.dump(self._settings, f, indent=2)
        except OSError:
            pass

    def get_editor_padding_x(self) -> int:
        return int(self._settings.get("editorPaddingX", 0) or 0)

    def set_editor_padding_x(self, value: int) -> None:
        self._settings["editorPaddingX"] = max(0, min(3, int(value)))
        self.save()

    def show_hardware_cursor(self) -> bool:
        return bool(self._settings.get("showHardwareCursor", False))

    def set_show_hardware_cursor(self, value: bool) -> None:
        self._settings["showHardwareCursor"] = bool(value)
        self.save()