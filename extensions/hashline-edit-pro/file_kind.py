"""Port of src/file-kind.ts — classify a path as directory / image / text / binary / too_large.

MIME sniffing uses a compact magic-byte table (the node build uses the ``file-type``
package); the goal is the same: reject binaries/images/directories with clear errors and
read text files.
"""

from __future__ import annotations

import os

from .constants import MAX_BYTES, SNIFF_BYTES
from .utils import assert_line_limit, line_limit_more_than_message

IMG_TYPES = {
    "image/bmp",
    "image/gif",
    "image/jpeg",
    "image/png",
    "image/webp",
}

TEXT_TYPES = {
    "application/rtf",
    "application/xml",
    "application/x-ms-regedit",
}

# (offset, magic, mime) — longest/most-specific first where it matters.
_MAGIC = [
    (0, b"\x89PNG\r\n\x1a\n", "image/png"),
    (0, b"\xff\xd8\xff", "image/jpeg"),
    (0, b"GIF87a", "image/gif"),
    (0, b"GIF89a", "image/gif"),
    (0, b"BM", "image/bmp"),
    (0, b"%PDF", "application/pdf"),
    (0, b"PK\x03\x04", "application/zip"),
    (0, b"\x7fELF", "application/x-executable"),
    (0, b"\x1f\x8b", "application/gzip"),
    (0, b"BZh", "application/x-bzip2"),
    (0, b"\xfd7zXZ", "application/x-xz"),
]


def _sniff_mime_type(sample: bytes):
    if sample[:4] == b"RIFF" and sample[8:12] == b"WEBP":
        return "image/webp"
    for offset, magic, mime in _MAGIC:
        end = offset + len(magic)
        if len(sample) >= end and sample[offset:end] == magic:
            return mime
    return None


def _detect_text_bom(sample: bytes):
    if len(sample) >= 4 and sample[0:4] == b"\xff\xfe\x00\x00":
        return "UTF-32LE"
    if len(sample) >= 4 and sample[0:4] == b"\x00\x00\xfe\xff":
        return "UTF-32BE"
    if len(sample) >= 2 and sample[0:2] == b"\xff\xfe":
        return "UTF-16LE"
    if len(sample) >= 2 and sample[0:2] == b"\xfe\xff":
        return "UTF-16BE"
    return None


def _is_text_type(mime_type: str) -> bool:
    return mime_type.startswith("text/") or mime_type in TEXT_TYPES


def _looks_like_text(sample: bytes) -> bool:
    if b"\x00" in sample:
        return False
    try:
        sample.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


def load_file_kind_and_text(file_path: str, options=None):
    options = options or {}
    path_stat = os.stat(file_path)
    if os.path.isdir(file_path):
        return {"kind": "directory"}
    if not os.path.isfile(file_path):
        return {"kind": "binary", "description": "unsupported file type"}
    if path_stat.st_size > MAX_BYTES:
        return {"kind": "too_large", "description": f"exceeds the {MAX_BYTES // (1024 * 1024)}MB size limit"}

    identity = {
        "dev": path_stat.st_dev,
        "ino": path_stat.st_ino,
        "mtimeMs": int(path_stat.st_mtime * 1000),
        "size": path_stat.st_size,
    }

    with open(file_path, "rb") as f:
        sample = f.read(SNIFF_BYTES)
        if len(sample) == 0:
            return {"kind": "text", "text": "", "identity": identity}

        text_bom = _detect_text_bom(sample)
        if text_bom:
            return {"kind": "binary", "description": f"{text_bom} encoded text"}

        detected = _sniff_mime_type(sample)
        if detected is not None and not _is_text_type(detected) and not _looks_like_text(sample):
            if detected in IMG_TYPES:
                return {"kind": "image", "mimeType": detected}
            return {"kind": "binary", "description": detected}
        if detected is None and b"\x00" in sample:
            return {"kind": "binary", "description": "contains NUL bytes"}

        # Read the whole file and decode leniently as UTF-8.
        f.seek(0)
        raw = f.read()

    max_lines = options.get("maxLines")
    had_errors = False
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("utf-8", errors="replace")
        had_errors = True

    if "\x00" in text:
        return {"kind": "binary", "description": "contains NUL bytes"}

    if max_lines is not None and len(text) > 0:
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        assert_line_limit(normalized, options.get("displayPath") or file_path, max_lines)

    result = {"kind": "text", "text": text, "identity": identity}
    if had_errors:
        result["hadUtf8DecodeErrors"] = True
    return result
