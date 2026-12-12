"""Port of tau-ai/src/utils/identity.ts: client identity and request headers."""

from __future__ import annotations

import platform
import sys
from typing import Optional
from urllib.parse import urlparse

TAU_AI_VERSION = "0.1"

TAU_ATTRIBUTION = {"name": "tau", "url": "https://tau.dev", "categories": ["cli-agent"]}

NVIDIA_NIM_HOST = "integrate.api.nvidia.com"
OPENCODE_HOST = "opencode.ai"


def merge_client_identity(*sources):
    merged = None
    for source in sources:
        if not source:
            continue
        merged = dict(merged) if merged else {}
        for key in ("user_agent", "userAgent", "attribution", "version"):
            if key in source:
                merged[key] = source[key]
    return merged


def get_client_version(identity: Optional[dict] = None) -> str:
    if identity and "version" in identity:
        return identity["version"]
    return TAU_AI_VERSION


def format_user_agent(identity: Optional[dict] = None) -> str:
    mode = "detailed"
    if identity:
        mode = identity.get("userAgent", identity.get("user_agent", "detailed"))
    if isinstance(mode, dict):
        return mode.get("custom", "")
    if mode == "short":
        return "tau"
    product = f"tau/{get_client_version(identity)}"
    runtime = f"python/{sys.version.split()[0]}"
    machine = platform.machine().lower()
    system = platform.system().lower()
    return f"{product} ({system}; {runtime}; {machine})"


def _matches_host(base_url: str, expected_host: str) -> bool:
    try:
        return urlparse(base_url).hostname == expected_host
    except Exception:
        return False


def _is_open_router(target: dict) -> bool:
    return target.get("provider") == "openrouter" or "openrouter.ai" in target.get("baseUrl", "")


def _is_nvidia_nim(target: dict) -> bool:
    return target.get("provider") == "nvidia" or _matches_host(target.get("baseUrl", ""), NVIDIA_NIM_HOST)


def _is_open_code(target: dict) -> bool:
    return (
        target.get("provider") in ("opencode", "opencode-go")
        or _matches_host(target.get("baseUrl", ""), OPENCODE_HOST)
    )


def get_attribution_headers(target: dict, identity: Optional[dict] = None) -> dict:
    attribution = (identity or {}).get("attribution")
    if not attribution:
        return {}
    name = attribution.get("name")
    url = attribution.get("url")
    categories = attribution.get("categories")
    if _is_open_router(target):
        headers = {"HTTP-Referer": url, "X-OpenRouter-Title": name}
        if categories:
            headers["X-OpenRouter-Categories"] = ",".join(categories)
        return headers
    if _is_nvidia_nim(target):
        return {"X-BILLING-INVOKE-ORIGIN": name[:1].upper() + name[1:]}
    if _is_open_code(target):
        return {"x-opencode-client": name}
    return {}


def get_identity_headers(target: dict, identity: Optional[dict] = None) -> dict:
    return {"User-Agent": format_user_agent(identity), **get_attribution_headers(target, identity)}