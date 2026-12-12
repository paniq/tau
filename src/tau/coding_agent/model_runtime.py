"""Port of core/model-config.ts, core/model-runtime.ts, core/provider-composer.ts (local subset).

Loads models.json, resolves provider credentials, and dispatches streams by API type.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from typing import Optional

from ..ai.types import Model
from .config import get_auth_path, get_models_path

ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
ENV_VAR_NAME_PREFIX_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*")

_command_result_cache: dict[str, Optional[str]] = {}


def _strip_bom(content: str) -> str:
    return content[1:] if content.startswith("\ufeff") else content


def _strip_json_comments(content: str) -> str:
    # Minimal JSON comment stripper (line and block comments outside strings).
    result = []
    in_string = False
    escape = False
    i = 0
    n = len(content)
    while i < n:
        ch = content[i]
        if in_string:
            result.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            result.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n:
            nxt = content[i + 1]
            if nxt == "/":
                while i < n and content[i] != "\n":
                    i += 1
                continue
            if nxt == "*":
                i += 2
                while i + 1 < n and not (content[i] == "*" and content[i + 1] == "/"):
                    i += 1
                i += 2
                continue
        result.append(ch)
        i += 1
    return "".join(result)


def _run_command(config: str) -> Optional[str]:
    if config in _command_result_cache:
        return _command_result_cache[config]
    from ..shell_utils import get_shell_config, SHELL_COMMAND_ENV_VAR

    shell_config = get_shell_config()
    try:
        env = dict(os.environ)
        result = subprocess.run(
            [shell_config.shell, *shell_config.args, config[1:]],
            capture_output=True,
            timeout=30,
            env=env,
        )
        value = result.stdout.decode("utf-8", errors="replace").strip() if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        value = None
    _command_result_cache[config] = value
    return value


def _parse_template(config: str) -> list:
    parts = []
    index = 0
    while index < len(config):
        dollar_index = config.find("$", index)
        if dollar_index < 0:
            tail = config[index:]
            if tail:
                if parts and parts[-1][0] == "literal":
                    parts[-1] = ("literal", parts[-1][1] + tail)
                else:
                    parts.append(("literal", tail))
            break
        literal = config[index:dollar_index]
        if literal:
            if parts and parts[-1][0] == "literal":
                parts[-1] = ("literal", parts[-1][1] + literal)
            else:
                parts.append(("literal", literal))
        next_char = config[dollar_index + 1] if dollar_index + 1 < len(config) else ""
        if next_char in ("$", "!"):
            if parts and parts[-1][0] == "literal":
                parts[-1] = ("literal", parts[-1][1] + next_char)
            else:
                parts.append(("literal", next_char))
            index = dollar_index + 2
            continue
        if next_char == "{":
            end_index = config.find("}", dollar_index + 2)
            if end_index < 0:
                if parts and parts[-1][0] == "literal":
                    parts[-1] = ("literal", parts[-1][1] + "$")
                else:
                    parts.append(("literal", "$"))
                index = dollar_index + 1
                continue
            name = config[dollar_index + 2:end_index]
            if ENV_VAR_NAME_RE.match(name):
                parts.append(("env", name))
            else:
                segment = config[dollar_index:end_index + 1]
                if parts and parts[-1][0] == "literal":
                    parts[-1] = ("literal", parts[-1][1] + segment)
                else:
                    parts.append(("literal", segment))
            index = end_index + 1
            continue
        match = ENV_VAR_NAME_PREFIX_RE.match(config[dollar_index + 1:])
        if match:
            parts.append(("env", match.group(0)))
            index = dollar_index + 1 + len(match.group(0))
            continue
        if parts and parts[-1][0] == "literal":
            parts[-1] = ("literal", parts[-1][1] + "$")
        else:
            parts.append(("literal", "$"))
        index = dollar_index + 1
    return parts


def resolve_config_value(config: str, env: Optional[dict] = None) -> Optional[str]:
    """Resolve a models.json value: "!command", "$ENV" templates, or literal."""
    if config.startswith("!"):
        return _run_command(config)
    parts = _parse_template(config)
    resolved = ""
    for kind, value in parts:
        if kind == "literal":
            resolved += value
            continue
        env_value = (env or {}).get(value) or os.environ.get(value)
        if not env_value:
            return None
        resolved += env_value
    return resolved


def is_config_value_configured(config: str, env: Optional[dict] = None) -> bool:
    return resolve_config_value(config, env) is not None


@dataclass
class ProviderEntry:
    provider_id: str
    name: Optional[str] = None
    base_url: Optional[str] = None
    api_key: Optional[str] = None
    api: Optional[str] = None
    headers: Optional[dict] = None
    auth_header: bool = False
    compat: Optional[dict] = None
    models: list = field(default_factory=list)
    model_overrides: dict = field(default_factory=dict)


class ModelRuntime:
    """Port of ModelRuntime: models.json-backed model registry with auth resolution."""

    def __init__(self, models_path: Optional[str] = None):
        self._path = models_path if models_path is not None else get_models_path()
        self._providers: dict[str, ProviderEntry] = {}
        self._models: dict[tuple[str, str], Model] = {}
        self._error: Optional[str] = None
        self._load()

    def _load(self) -> None:
        self._providers.clear()
        self._models.clear()
        self._error = None
        if not self._path or not os.path.exists(self._path):
            return
        try:
            with open(self._path, "r", encoding="utf-8") as f:
                content = f.read()
        except OSError as error:
            self._error = f"Failed to load models.json: {error}\n\nFile: {self._path}"
            return
        try:
            parsed = json.loads(_strip_json_comments(_strip_bom(content)))
        except json.JSONDecodeError as error:
            self._error = f"Failed to parse models.json: {error}\n\nFile: {self._path}"
            return
        if not isinstance(parsed, dict) or not isinstance(parsed.get("providers"), dict):
            self._error = f"Invalid models.json schema:\n  - root: expected an object\n\nFile: {self._path}"
            return
        for provider_id, provider in parsed["providers"].items():
            entry = ProviderEntry(
                provider_id=provider_id,
                name=provider.get("name"),
                base_url=provider.get("baseUrl"),
                api_key=provider.get("apiKey"),
                api=provider.get("api"),
                headers=provider.get("headers"),
                auth_header=bool(provider.get("authHeader", False)),
                compat=provider.get("compat"),
                models=provider.get("models") or [],
                model_overrides=provider.get("modelOverrides") or {},
            )
            self._providers[provider_id] = entry
            for model_def in entry.models:
                model = self._build_model(entry, model_def)
                if model:
                    self._models[(provider_id, model.id)] = model

    def _build_model(self, entry: ProviderEntry, model_def: dict) -> Optional[Model]:
        model_id = model_def.get("id")
        if not model_id:
            return None
        override = entry.model_overrides.get(model_id, {})
        merged = {**model_def, **{k: v for k, v in override.items() if v is not None}}
        cost = merged.get("cost") or {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}
        headers = merged.get("headers") or entry.headers
        resolved_headers = None
        if headers:
            resolved_headers = {}
            for key, value in headers.items():
                resolved = resolve_config_value(value)
                if resolved is not None:
                    resolved_headers[key] = resolved
        return Model(
            id=model_id,
            name=merged.get("name") or model_id,
            api=merged.get("api") or entry.api or "",
            provider=entry.provider_id,
            base_url=merged.get("baseUrl") or entry.base_url or "",
            input=merged.get("input") or ["text"],
            input_limits=merged.get("inputLimits"),
            cost={
                "input": cost.get("input", 0),
                "output": cost.get("output", 0),
                "cacheRead": cost.get("cacheRead", 0),
                "cacheWrite": cost.get("cacheWrite", 0),
            },
            headers=resolved_headers,
            reasoning=bool(merged.get("reasoning", False)),
            thinking_level_map=merged.get("thinkingLevelMap"),
            prompt_cache=merged.get("promptCache"),
            context_window=int(merged.get("contextWindow") or 128000),
            max_tokens=int(merged.get("maxTokens") or 16384),
            sampling_params=merged.get("samplingParams"),
            sampling_params_by_thinking_level=merged.get("samplingParamsByThinkingLevel"),
            compat=merged.get("compat") or entry.compat,
        )

    def get_error(self):
        return self._error

    def get_provider(self, provider_id: str) -> Optional[ProviderEntry]:
        return self._providers.get(provider_id)

    def get_provider_ids(self) -> list:
        return list(self._providers.keys())

    def get_model(self, provider_id: str, model_id: str) -> Optional[Model]:
        return self._models.get((provider_id, model_id))

    def get_models(self, provider_id: Optional[str] = None) -> list:
        if provider_id:
            return [m for (p, _), m in self._models.items() if p == provider_id]
        return list(self._models.values())

    def _auth_configured(self, provider_id: str) -> bool:
        entry = self._providers.get(provider_id)
        if entry is None:
            return False
        if entry.api_key and resolve_config_value(entry.api_key) is not None:
            return True
        # auth.json stored credentials
        try:
            with open(get_auth_path(), "r", encoding="utf-8") as f:
                auth = json.load(f)
            if isinstance(auth, dict) and provider_id in auth:
                return True
        except (OSError, json.JSONDecodeError):
            pass
        return False

    def has_configured_auth(self, provider_id: str) -> bool:
        return self._auth_configured(provider_id)

    def get_available_snapshot(self) -> list:
        return [m for m in self._models.values() if self._auth_configured(m.provider)]

    def get_api_key_and_headers(self, model: Model) -> dict:
        """Port of ModelRegistry.getApiKeyAndHeaders."""
        entry = self._providers.get(model.provider)
        headers = {}
        if entry and entry.headers:
            for key, value in entry.headers.items():
                resolved = resolve_config_value(value)
                if resolved is not None:
                    headers[key] = resolved
        if model.headers:
            headers.update(model.headers)
        if entry is None or not entry.api_key:
            if entry and entry.auth_header:
                return {"ok": False, "error": f'No API key found for "{model.provider}"'}
            return {"ok": True, "headers": headers}
        api_key = resolve_config_value(entry.api_key)
        if api_key is None:
            return {"ok": False, "error": f'No API key found for "{model.provider}"'}
        return {"ok": True, "apiKey": api_key, "headers": headers}

    # -- stream dispatch

    def stream_simple(self, model: Model, context: dict, options: Optional[dict] = None):
        options = dict(options or {})
        auth = self.get_api_key_and_headers(model)
        if not auth.get("ok"):
            raise RuntimeError(auth.get("error", "no auth"))
        options.setdefault("apiKey", auth.get("apiKey"))
        merged_headers = dict(auth.get("headers") or {})
        existing = options.get("headers") or {}
        options["headers"] = {**merged_headers, **existing}
        if model.api == "openai-completions":
            from ..ai.api.openai_completions import stream_simple as openai_stream_simple

            return openai_stream_simple(model, context, options)
        raise NotImplementedError(f"API not supported by this port yet: {model.api}")

    def stream(self, model: Model, context: dict, options: Optional[dict] = None):
        return self.stream_simple(model, context, options)