"""Port of src/fs-write.ts — atomic writes and target resolution.

writeAtomic writes via a temp file in the target directory then renames, optionally
refusing to write if the target's identity (dev/ino/mtime/size) changed since it was read
(a lost-update guard). Hard-linked targets are written in place.
"""

from __future__ import annotations

import os
import tempfile

from .paths import to_cwd
from .utils import map_io_error


def resolve_in_cwd(path: str, cwd: str):
    absolute = to_cwd(path, cwd)
    resolved = os.path.realpath(absolute)
    return {"absolute": absolute, "resolved": resolved}


def _same_identity(actual: dict, expected: dict) -> bool:
    if actual["dev"] != expected["dev"] or actual["ino"] != expected["ino"]:
        return False
    if expected.get("mtimeMs") is not None and actual["mtimeMs"] != expected["mtimeMs"]:
        return False
    if expected.get("size") is not None and actual["size"] != expected["size"]:
        return False
    return True


def _stat_identity(path: str):
    st = os.stat(path)
    return {
        "dev": st.st_dev,
        "ino": st.st_ino,
        "mtimeMs": int(st.st_mtime * 1000),
        "size": st.st_size,
        "mode": st.st_mode & 0o7777,
        "nlink": st.st_nlink,
    }


def _path_changed(path: str):
    return ValueError(f"[E_PATH_CHANGED] Refusing to write {path}: the target changed after it was read.")


def write_atomic(path: str, content: str, expected_identity=None, restore_mode=None) -> None:
    try:
        _write_atomic_raw(path, content, expected_identity, restore_mode)
    except ValueError:
        raise
    except OSError as error:
        raise map_io_error(error, "write", path)


def _write_atomic_raw(path: str, content: str, expected_identity, restore_mode) -> None:
    target_path = os.path.realpath(path)
    data = content.encode("utf-8")

    existing = None
    try:
        existing = _stat_identity(target_path)
    except FileNotFoundError:
        existing = None
    except OSError as error:
        from .utils import io_error_code

        if io_error_code(error) != "E_NOT_FOUND":
            raise

    if expected_identity and (existing is None or not _same_identity(existing, expected_identity)):
        raise _path_changed(path)

    # Hard-linked target: write in place to preserve the other links.
    if existing is not None and existing["nlink"] > 1:
        with open(target_path, "r+b") as f:
            f.write(data)
            f.truncate(len(data))
            try:
                os.chmod(target_path, existing["mode"])
            except OSError:
                pass
            f.flush()
            os.fsync(f.fileno())
        return

    directory = os.path.dirname(target_path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=".tmp-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            mode = existing["mode"] if existing else restore_mode
            if mode is not None:
                try:
                    os.chmod(temp_path, mode)
                except OSError:
                    pass
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise

    try:
        if existing is not None:
            final = os.lstat(target_path)
            if os.path.islink(target_path) or not _same_identity(
                {"dev": final.st_dev, "ino": final.st_ino, "mtimeMs": int(final.st_mtime * 1000), "size": final.st_size},
                existing,
            ):
                raise _path_changed(path)
        os.replace(temp_path, target_path)
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise
