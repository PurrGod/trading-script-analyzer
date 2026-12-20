"""Shared lock for GEX archive readers/writers.

``watch`` appends 5 s frames while ``gex_backfill --merge`` reads, repairs and
rewrites the SAME per-symbol/day file. Without a shared lock a merge could
rewrite the file from a snapshot taken before a live append, losing that frame
(or a crash mid-write could truncate the session). Both paths take this
advisory lock around their whole file operation.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:  # non-POSIX fallback: no cross-process lock
    fcntl = None


@contextmanager
def archive_lock(directory: Path):
    """Exclusive cross-process lock for the archive files in ``directory``."""
    if fcntl is None:
        yield
        return
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    lock_path = directory / ".gex_archive.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
