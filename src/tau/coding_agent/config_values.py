"""Port of core/resolve-config-value.ts: config values may be shell commands (`!cmd`),
environment variable templates (`${NAME}` or `$NAME`), or literals. Results of command
values are cached for the process lifetime."""

from __future__ import annotations

import os
import re
import subprocess

ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
ENV_VAR_NAME_PREFIX_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*")

_command_cache: dict = {}


def _resolve_env(name: str, env=None):
    value = (env or {}).get(name) or os.environ.get(name)
    return value or None


def parse_config_value_template(config: str) -> list:
    """Split a config string into ("literal", text) / ("env", name) parts."""
    parts: list = []

    def append_literal(value: str):
        if not value:
            return
        if parts and parts[-1][0] == "literal":
            parts[-1] = ("literal", parts[-1][1] + value)
        else:
            parts.append(("literal", value))

    index = 0
    while index < len(config):
        dollar = config.find("$", index)
        if dollar < 0:
            append_literal(config[index:])
            break
        append_literal(config[index:dollar])
        next_char = config[dollar + 1] if dollar + 1 < len(config) else ""
        if next_char in ("$", "!"):
            append_literal(next_char)
            index = dollar + 2
            continue
        if next_char == "{":
            end = config.find("}", dollar + 2)
            if end < 0:
                append_literal("$")
                index = dollar + 1
                continue
            name = config[dollar + 2 : end]
            if ENV_VAR_NAME_RE.match(name):
                parts.append(("env", name))
            else:
                append_literal(config[dollar : end + 1])
            index = end + 1
            continue
        match = ENV_VAR_NAME_PREFIX_RE.match(config[dollar + 1 :])
        if match:
            parts.append(("env", match.group(0)))
            index = dollar + 1 + len(match.group(0))
            continue
        append_literal("$")
        index = dollar + 1
    return parts


def _resolve_template(parts: list, env=None):
    resolved = ""
    for kind, value in parts:
        if kind == "literal":
            resolved += value
            continue
        env_value = _resolve_env(value, env)
        if env_value is None:
            return None
        resolved += env_value
    return resolved


def is_config_value_configured(config: str, env=None) -> bool:
    if config.startswith("!"):
        return True
    for kind, name in parse_config_value_template(config):
        if kind == "env" and _resolve_env(name, env) is None:
            return False
    return True


def resolve_config_value(config: str, env=None):
    """Resolve a config value. Returns None when an environment variable is missing."""
    if config.startswith("!"):
        if config in _command_cache:
            return _command_cache[config]
        result = subprocess.run(
            ["/bin/bash", "-c", config[1:]],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            raise ValueError(f"command config value failed: {config}\n{result.stderr.strip()}")
        value = result.stdout
        _command_cache[config] = value
        return value
    return _resolve_template(parse_config_value_template(config), env)


def resolve_config_value_or_throw(config: str, what: str) -> str:
    resolved = resolve_config_value(config)
    if resolved is None:
        missing = [
            name
            for kind, name in parse_config_value_template(config)
            if kind == "env" and _resolve_env(name) is None
        ]
        raise ValueError(f"{what}: missing environment variable(s): {', '.join(missing)}")
    return resolved