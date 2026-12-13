"""Extension discovery and import.

Discovery mirrors the node build's ``discoverAndLoadExtensions``:

1. project-local ``<cwd>/.tau/extensions/``
2. global ``<agentDir>/extensions/``
3. configured paths from ``settings.json`` ``packages`` (resolved relative to the agent
   dir for user scope). An entry may be commented out by prefixing its path with ``#``.

A package entry that is a directory resolves to ``index.py`` (or a ``tau-extension.json``
manifest, or every top-level ``*.py``); a directory entry is imported as a proper Python
package so its submodules and intra-package imports work. A bare ``.py`` file is imported
as a standalone module. Each module is activated by calling its ``activate(api)``
(or ``setup(api)``) function.
"""

from __future__ import annotations

import hashlib
import importlib.machinery
import importlib.util
import json
import os
import re
import sys
from typing import List, Optional

from .api import ExtensionAPI


def _sanitize(name: str) -> str:
    return re.sub(r"[^0-9a-zA-Z_]", "_", name)


def _unique_name(kind: str, path: str) -> str:
    digest = hashlib.sha1(os.fsencode(path)).hexdigest()[:10]
    return f"_tau_ext_{kind}_{_sanitize(os.path.basename(path))}_{digest}"


def _resolve_extension_entries(directory: str) -> Optional[List[str]]:
    """Resolve a directory to its entry file(s), mirroring resolveExtensionEntries."""
    index = os.path.join(directory, "index.py")
    if os.path.exists(index):
        return [index]

    manifest_path = os.path.join(directory, "tau-extension.json")
    if os.path.exists(manifest_path):
        try:
            with open(manifest_path, "r", encoding="utf-8") as f:
                manifest = json.load(f)
            entries = manifest.get("extensions") or []
            resolved = []
            for entry in entries:
                entry_path = os.path.realpath(os.path.join(directory, entry))
                if os.path.exists(entry_path):
                    resolved.append(entry_path)
            if resolved:
                return resolved
        except (OSError, json.JSONDecodeError):
            pass

    # Fall back to every top-level *.py (one level, like node's discoverExtensionsInDir).
    try:
        files = [
            os.path.join(directory, name)
            for name in sorted(os.listdir(directory))
            if name.endswith(".py") and os.path.isfile(os.path.join(directory, name))
        ]
    except OSError:
        return None
    return files or None


def _discover_in_dir(directory: str) -> List[str]:
    if not os.path.isdir(directory):
        return []
    discovered = []
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return []
    for name in names:
        entry_path = os.path.join(directory, name)
        if os.path.isfile(entry_path) and name.endswith(".py"):
            discovered.append(entry_path)
        elif os.path.isdir(entry_path):
            discovered.extend(_resolve_extension_entries(entry_path) or [])
    return discovered


def discover_extension_paths(settings_manager, cwd: str, agent_dir: str) -> List[str]:
    """Collect extension entry file paths from the standard locations + settings packages."""
    paths: List[str] = []
    seen = set()

    def add(entries):
        for entry in entries:
            resolved = os.path.realpath(entry)
            if resolved not in seen:
                seen.add(resolved)
                paths.append(entry)

    # 1. project-local, 2. global standard directories.
    add(_discover_in_dir(os.path.join(cwd, ".tau", "extensions")))
    add(_discover_in_dir(os.path.join(agent_dir, "extensions")))

    # 3. configured packages from settings.json (user scope, relative to agent dir).
    packages = settings_manager.get("packages") or [] if settings_manager else []
    for pkg in packages:
        source = pkg.get("source") if isinstance(pkg, dict) else pkg
        if not isinstance(source, str):
            continue
        source = source.strip()
        if not source or source.startswith("#"):
            # Commented-out package line (JSON has no comments).
            continue
        resolved = source if os.path.isabs(source) else os.path.join(agent_dir, source)
        resolved = os.path.normpath(resolved)
        if os.path.isdir(resolved):
            add(_resolve_extension_entries(resolved) or _discover_in_dir(resolved))
        elif os.path.exists(resolved) and resolved.endswith(".py"):
            add([resolved])
        # Missing paths and non-Python entries (e.g. TypeScript extensions) are skipped
        # silently, like node's resolveLocalExtensionSource skips unloadable sources.
    return paths


def _load_as_package(directory: str, init_file: str):
    pkg_name = _unique_name("pkg", directory)
    if pkg_name in sys.modules:
        return sys.modules[pkg_name]
    loader = importlib.machinery.SourceFileLoader(pkg_name, init_file)
    spec = importlib.machinery.ModuleSpec(pkg_name, loader, is_package=True)
    spec.submodule_search_locations = [directory]
    module = importlib.util.module_from_spec(spec)
    sys.modules[pkg_name] = module
    try:
        loader.exec_module(module)
    except BaseException:
        sys.modules.pop(pkg_name, None)
        raise
    return module


def _load_as_module(file_path: str):
    mod_name = _unique_name("mod", file_path)
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, file_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(mod_name, None)
        raise
    return module


def _load_extension(entry_file: str):
    entry_file = os.path.realpath(entry_file)
    directory = os.path.dirname(entry_file)
    if os.path.basename(entry_file) == "index.py":
        return _load_as_package(directory, entry_file)
    return _load_as_module(entry_file)


def load_extensions(paths: List[str], host) -> List[dict]:
    """Import each entry file and activate it against ``host``. Returns loaded records."""
    loaded = []
    for entry_file in paths:
        try:
            module = _load_extension(entry_file)
        except Exception as error:  # noqa: BLE001 - a broken extension must not kill tau
            print(f"[extensions] failed to load {entry_file}: {error}", file=sys.stderr)
            continue
        activate = getattr(module, "activate", None) or getattr(module, "setup", None)
        if not callable(activate):
            print(f"[extensions] {entry_file} defines no activate(api)", file=sys.stderr)
            continue
        api = ExtensionAPI(host, module.__name__)
        try:
            activate(api)
        except Exception as error:  # noqa: BLE001
            print(f"[extensions] {entry_file} activate() failed: {error}", file=sys.stderr)
            continue
        loaded.append({"name": module.__name__, "module": module, "api": api, "path": entry_file})
    host._extensions = loaded
    return loaded
