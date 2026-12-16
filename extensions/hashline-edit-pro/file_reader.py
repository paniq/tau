"""Port of src/file-reader.ts — normalized file reading with allocated anchors."""

from __future__ import annotations

import os

from .file_kind import load_file_kind_and_text
from .fs_write import resolve_in_cwd
from .paths import to_cwd, to_display_path
from .normalize import detect_ending, to_lf, strip_bom
from .line_endings import split_separators
from .utils import abort_if, assert_line_limit
from .hashline.hash import line_hashes
from .hashline.hasher import line_checksum
from .validation import val_kind, val_access
from . import hash_store


def read_norm_file(path: str, cwd: str, options=None):
    options = options or {}
    absolute_path = to_cwd(path, cwd)
    resolved_result = resolve_in_cwd(path, cwd)
    resolved_path = resolved_result["resolved"]
    signal = options.get("signal")
    access_mode = options.get("accessMode", os.R_OK)

    abort_if(signal)
    val_access(resolved_path, path, access_mode)

    abort_if(signal)
    preloaded_norm = options.get("preloadedNorm")
    if preloaded_norm:
        return preloaded_norm

    file = options.get("preloadedFile") or load_file_kind_and_text(
        resolved_path, {"maxLines": options.get("maxLines"), "displayPath": path}
    )
    val_kind(file, path)
    abort_if(signal)
    bom, raw_content = strip_bom(file.get("text", ""))
    original_ending = detect_ending(raw_content)
    ending_separators = split_separators(raw_content)
    normalized = to_lf(raw_content)

    max_lines = options.get("maxLines")
    if max_lines is not None:
        assert_line_limit(normalized, path, max_lines)

    store = options.get("store") if options.get("store") is not None else hash_store.load_hash_store()
    persist = options.get("noPersist") is not True
    file_hashes = line_hashes(normalized, resolved_path, None, store, persist, options.get("dryRun") is True)
    identity = file.get("identity")
    if not identity:
        st = os.stat(resolved_path)
        identity = {
            "dev": st.st_dev,
            "ino": st.st_ino,
            "mtimeMs": int(st.st_mtime * 1000),
            "size": st.st_size,
        }
    return {
        "absolutePath": resolved_path,
        "normalized": normalized,
        "bom": bom,
        "originalEnding": original_ending,
        "endingSeparators": ending_separators,
        "fileHashes": file_hashes,
        "identity": identity,
        "hadUtf8DecodeErrors": file.get("hadUtf8DecodeErrors") is True,
    }


def file_snap(absolute_path: str):
    resolved = os.path.realpath(absolute_path)
    st = os.stat(resolved)
    canonical = resolved
    snapshot_id = f"v2|{canonical}|{st.st_ino}|{int(st.st_mtime*1000)}|{int(st.st_ctime*1000)}|{st.st_size}"
    return {
        "snapshotId": snapshot_id,
        "ino": st.st_ino,
        "mtimeMs": int(st.st_mtime * 1000),
        "ctimeMs": int(st.st_ctime * 1000),
        "size": st.st_size,
    }


def safe_snap_id(absolute_path: str, context: str):
    try:
        return file_snap(absolute_path)["snapshotId"]
    except OSError:
        return None
