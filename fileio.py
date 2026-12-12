"""Saving files so that a power cut leaves the old file or the new one, never an empty one.

Write a temporary file next to the target, fsync it, rename it over the target, then fsync
the folder so the rename itself is on disk.
"""

import os


def replace_synced(tmp: str, path: str) -> None:
    """Rename a finished temporary file over `path`, with its data and the rename on disk."""
    fd = os.open(tmp, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    try:
        fd = os.open(os.path.dirname(os.path.abspath(path)), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass                    # some filesystems can't sync a folder; the file itself is
    finally:
        os.close(fd)


def write_atomic(path: str, data, mode: int = 0o644) -> None:
    """Replace `path` with `data` (str or bytes). On failure the old file is left as it was."""
    tmp = path + ".tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        with os.fdopen(fd, "wb") as f:
            f.write(data.encode() if isinstance(data, str) else data)
        replace_synced(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
