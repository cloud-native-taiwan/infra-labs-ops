"""Non-blocking advisory file lock, so overlapping runs of a job cannot race."""
from __future__ import annotations

import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


class LockHeld(Exception):
    """Raised when another process holds the lock."""


@contextmanager
def exclusive_lock(path: str) -> Iterator[None]:
    """Hold an exclusive ``flock`` on ``path`` for the ``with`` body.

    Raises ``LockHeld`` at once instead of waiting for the current holder.
    """
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    # O_NOFOLLOW refuses to open the lock path if it is a symlink, so a
    # pre-planted symlink cannot redirect (or truncate) an arbitrary file. No
    # O_TRUNC: the lock's contents are irrelevant; flock() is what matters.
    # Closing the handle releases the flock; no explicit LOCK_UN needed.
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise LockHeld(path) from exc
        yield
