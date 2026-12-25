"""Coordinate memory-heavy maintenance and return unused glibc pages."""

import ctypes
import fcntl
import logging
import os
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)
_owner = threading.local()


@contextmanager
def maintenance_memory_slot(db_path: Optional[str] = None) -> Iterator[None]:
    """Serialize the queue and direct import retries sharing the same data volume."""
    from backend.core import db

    database = Path(db_path or db.DB_PATH).resolve()
    lock_path = database.with_name(database.name + ".maintenance.lock")
    # A queue handler may itself run import stages. Reopening the same file and
    # taking a second exclusive flock on this thread would block indefinitely.
    if getattr(_owner, "path", None) == lock_path:
        yield
        return

    previous = getattr(_owner, "path", None)
    with os.fdopen(os.open(lock_path, os.O_RDONLY | os.O_CREAT, 0o644), "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _owner.path = lock_path
        try:
            yield
        finally:
            _owner.path = previous


def trim_unused_native_memory() -> bool:
    """Keep live objects/caches intact; unsupported platforms are a no-op."""
    if sys.platform != "linux":
        return False
    try:
        libc = ctypes.CDLL(None)
        # Do not assume every Linux runtime uses glibc.
        getattr(libc, "gnu_get_libc_version")
        trim = libc.malloc_trim
        trim.argtypes = [ctypes.c_size_t]
        trim.restype = ctypes.c_int
        return trim(0) == 1
    except AttributeError:
        return False
    except OSError:
        logger.warning("Native memory trim unavailable", exc_info=True)
        return False
