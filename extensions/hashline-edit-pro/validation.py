"""Port of src/validation.ts — access and file-kind assertions."""

from __future__ import annotations

import os


def val_access(absolute_path: str, path: str, access_mode: int = os.R_OK) -> None:
    try:
        if access_mode & os.W_OK:
            if not os.access(absolute_path, os.W_OK):
                raise PermissionError
        else:
            if not os.access(absolute_path, os.R_OK):
                raise PermissionError
        if not os.path.exists(absolute_path):
            raise FileNotFoundError
    except FileNotFoundError:
        raise ValueError(f"[E_NOT_FOUND] File not found: {path}")
    except PermissionError:
        label = "not writable" if access_mode & os.W_OK else "not readable"
        raise ValueError(f"[E_ACCESS] File is {label}: {path}")
    except OSError as error:
        import errno

        if error.errno == errno.ELOOP:
            raise ValueError(f"[E_ACCESS] Too many symbolic links while resolving: {path}")
        raise ValueError(f"[E_ACCESS] Cannot access file: {path}")


def val_kind(file: dict, path: str) -> None:
    kind = file.get("kind")
    if kind == "directory":
        raise ValueError(f"[E_NOT_TEXT] Path is a directory: {path}. Use ls to inspect directories.")
    if kind == "binary":
        raise ValueError(f"[E_NOT_TEXT] Path is a binary file: {path} ({file.get('description')}).")
    if kind == "image":
        raise ValueError(f"[E_NOT_TEXT] Path is an image file: {path}.")
    if kind == "too_large":
        raise ValueError(
            f"[E_FILE_TOO_LARGE] File is too large: {path} ({file.get('description')}). "
            "For very large files, use write."
        )
