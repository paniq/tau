"""Port of src/auto-read-all.ts — attach project files (with live anchors) at agent start.

When ``autoReadAll`` is not "off", walks the project (respecting .gitignore via ripgrep,
plus vendor/name/pattern and custom ignore rules), reads text files within a byte budget,
and returns one injection message of ``=== path ===`` + ``anchor│content`` sections so the
model can edit attached files without reading them first.

The "outline" auto-read-all mode depended on the now-canceled ``outline`` tool, so it falls back to full mode.
The per-directory budget backlog is simplified to a single global budget.
"""

from __future__ import annotations

import fnmatch
import os
import re
import subprocess

from .constants import (
    AUTO_READ_ALL_MAX_FILES,
    AUTO_READ_ALL_MAX_FILE_BYTES,
    AUTO_READ_ALL_MIN_BUDGET_BYTES,
    AUTO_READ_ALL_MAX_BUDGET_BYTES,
)
from .file_kind import load_file_kind_and_text
from .file_reader import read_norm_file
from .hashline.hash import MAX_HASH_LINES
from .paths import to_cwd
from .utils import split_lines
from .tools.read import fmt_read_preview
from . import anchor_registry
from .served import serve_rows
from . import hash_store

HEADER = (
    "[hashline auto-read-all] Every non-ignored project file is attached below as `=== path ===` then "
    "`anchor│content` rows with live anchors.\n"
    "Edit directly from the attachment with replace and insert; do not call read for attached files.\n"
    "Files listed as not attached can be read normally.\n"
    "Anchors are lowercase and stay valid until their line is edited."
)

EXCLUDED_SEGMENTS = {
    "vendor", "node_modules", "bower_components", "third_party", "thirdparty",
    "jspm_packages", ".venv", "venv", "site-packages", "__pycache__", ".tox",
    ".gradle", ".terraform", "pods", "carthage", "deriveddata", "coreui", "coreui-icons",
}
EXCLUDED_NAMES = {
    "package-lock.json", "yarn.lock", "composer.lock", "gemfile.lock", "cargo.lock",
    "poetry.lock", "pipfile.lock", "go.sum", "flake.lock", ".eslintcache",
    "_ide_helper.php", "_ide_helper_models.php", ".phpstorm.meta.php",
}
EXCLUDED_PATTERN_SUFFIXES = (
    ".min.js", ".min.css", ".min.mjs", "-min.js", "-min.css", ".umd.js", ".map", ".lock",
    "_pb2.py", ".pb.go", ".g.dart", ".freezed.dart", ".designer.cs", ".g.cs", ".snap",
)
EXCLUDED_PATTERN_INFIXES = (".bundle.", ".chunk.", ".generated.", ".gen.")


def is_excluded_by_segment(path: str) -> bool:
    lower = path.lower()
    for segment in lower.split("/"):
        if segment in EXCLUDED_SEGMENTS:
            return True
    return False


def is_excluded_by_pattern(base_lower: str) -> bool:
    return (
        any(base_lower.endswith(s) for s in EXCLUDED_PATTERN_SUFFIXES)
        or any(i in base_lower for i in EXCLUDED_PATTERN_INFIXES)
        or base_lower.startswith("coreui-icons.")
        or base_lower == "coreui.css"
    )


def _glob_to_regex(entry: str):
    entry = entry.strip().replace("\\", "/")
    if not entry:
        return None
    out = []
    i = 0
    while i < len(entry):
        c = entry[i]
        if c == "*":
            if entry[i : i + 2] == "**":
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile("^" + "".join(out) + "$")


def is_excluded_by_custom_ignore(path: str, custom_ignore) -> bool:
    posix = path.replace(os.sep, "/")
    for entry in custom_ignore or []:
        regex = _glob_to_regex(entry)
        if regex is None:
            continue
        base = posix.rsplit("/", 1)[-1]
        if regex.match(posix) or regex.match(base) or any(regex.match(part) for part in posix.split("/")):
            return True
    return False


def _list_files_rg(cwd: str):
    try:
        from tau.coding_agent.tools_manager import ensure_tool

        rg = ensure_tool("rg")
    except Exception:
        rg = None
    if not rg:
        import shutil

        rg = shutil.which("rg")
    if not rg:
        return None
    try:
        proc = subprocess.run([rg, "--files"], cwd=cwd, capture_output=True, text=True, errors="replace")
    except OSError:
        return None
    files = [line for line in proc.stdout.splitlines() if line.strip()]
    return files


def _walk_files(cwd: str):
    files = []
    for root, dirs, names in os.walk(cwd):
        dirs[:] = [d for d in dirs if d not in EXCLUDED_SEGMENTS and d != ".git"]
        for name in names:
            full = os.path.join(root, name)
            files.append(os.path.relpath(full, cwd))
    return files


def discover_files(cwd: str, ignore_dirs=None, require_git: bool = True):
    ignore_dirs = list(ignore_dirs or [])
    listed = _list_files_rg(cwd)
    if listed is None:
        listed = _walk_files(cwd)
    files = []
    skipped_by_name = 0
    for rel in listed:
        rel_posix = rel.replace(os.sep, "/")
        base = rel_posix.rsplit("/", 1)[-1].lower()
        if base in EXCLUDED_NAMES or is_excluded_by_segment(rel_posix) or is_excluded_by_pattern(base):
            skipped_by_name += 1
            continue
        if is_excluded_by_custom_ignore(rel_posix, ignore_dirs):
            skipped_by_name += 1
            continue
        files.append(rel_posix)
    files = files[:AUTO_READ_ALL_MAX_FILES]
    return {"files": files, "skippedByName": skipped_by_name, "discovered": len(listed)}


def auto_read_all_budget(model, mode: str = "full") -> int:
    context_window = 0
    if model is not None:
        context_window = getattr(model, "contextWindow", 0) or (model.get("contextWindow", 0) if isinstance(model, dict) else 0)
        if not isinstance(context_window, (int, float)) or context_window <= 0:
            context_window = 0
    from_context = int(context_window * 1.5)
    budget = max(AUTO_READ_ALL_MIN_BUDGET_BYTES, from_context)
    return budget if mode == "outline" else min(AUTO_READ_ALL_MAX_BUDGET_BYTES, budget)


def _render_file(file: str, cwd: str, store):
    try:
        norm = read_norm_file(file, cwd, {"maxLines": MAX_HASH_LINES, "store": store})
    except Exception:
        return None
    file_lines = split_lines(norm["normalized"])
    preview = fmt_read_preview(norm["normalized"], {}, norm["fileHashes"], norm["absolutePath"], AUTO_READ_ALL_MAX_BUDGET_BYTES, MAX_HASH_LINES)
    serve_rows(norm["absolutePath"], norm["fileHashes"], file_lines, preview["servedHashes"])
    complete = preview["truncation"] is None and not preview["blockedByLongLine"]
    return {"file": file, "text": f"=== {file} ===\n{preview['text']}", "complete": complete}


def build_auto_read_all_injection(cwd: str, budget_bytes: int, mode: str = "full", ignore_dirs=None, require_git: bool = True):
    if mode == "off":
        return None
    discovery = discover_files(cwd, ignore_dirs, require_git)
    if not discovery["files"]:
        return None
    store = hash_store.load_hash_store()
    sections = []
    omitted = []
    used_bytes = 0
    complete_files = 0
    for file in discovery["files"]:
        abs_path = to_cwd(file, cwd)
        try:
            size = os.path.getsize(abs_path)
        except OSError:
            size = None
        if size is not None and size > AUTO_READ_ALL_MAX_FILE_BYTES:
            omitted.append(file)
            continue
        if sections and used_bytes >= budget_bytes:
            omitted.append(file)
            continue
        section = _render_file(file, cwd, store)
        if section is None:
            omitted.append(file)
            continue
        section_bytes = len(section["text"].encode("utf-8")) + 1
        if sections and used_bytes + section_bytes > budget_bytes:
            omitted.append(file)
            continue
        sections.append(section)
        used_bytes += section_bytes
        if section["complete"]:
            complete_files += 1
    if not sections:
        return None
    coverage = f"[coverage: {complete_files} complete]"
    notes = []
    if discovery["skippedByName"]:
        notes.append(f"{discovery['skippedByName']} file(s) skipped by vendor/name/pattern rules")
    summary = "; ".join(notes) + "." if notes else "all discovered files attached."
    listed = ", ".join(omitted[:10]) + (f", ... (+{len(omitted) - 10} more)" if len(omitted) > 10 else "")
    omission_note = f" Not attached: {listed}. Use read for those." if omitted else ""
    footer = f"[hashline auto-read-all: {len(sections)} file(s) attached; {summary}{omission_note}]"
    reclaim = anchor_registry.format_anchor_reclaim_notice(anchor_registry.take_reclaimed_paths())
    text = f"{HEADER}\n\n{coverage}\n\n" + "\n\n".join(s["text"] for s in sections) + f"\n\n{footer}"
    if reclaim:
        text += f"\n{reclaim}"
    return {"text": text, "files": len(sections), "bytes": used_bytes, "omitted": omitted, "completeFiles": complete_files}
