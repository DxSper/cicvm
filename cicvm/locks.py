"""Coordinate snapshot readers and exclusive work across local processes."""

from __future__ import annotations

import contextlib
import errno
import os
import threading
from collections.abc import Iterator
from typing import BinaryIO


def try_lock(file: BinaryIO) -> bool:
    """Take a nonblocking, exclusive lock until this open file is closed."""
    try:
        if os.name == "nt":
            import msvcrt
            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        if e.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return False
        raise
    return True


class SharedLock:
    """`with lock:` holds it alone, `with lock.shared():` among readers. Not reentrant."""

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._readers = 0
        self._writer = False

    def __enter__(self) -> None:
        with self._changed:
            self._changed.wait_for(lambda: not self._writer and not self._readers)
            self._writer = True

    def __exit__(self, *_: object) -> None:
        with self._changed:
            self._writer = False
            self._changed.notify_all()

    @contextlib.contextmanager
    def shared(self) -> Iterator[None]:
        with self._changed:
            self._changed.wait_for(lambda: not self._writer)
            self._readers += 1
        try:
            yield
        finally:
            with self._changed:
                self._readers -= 1
                self._changed.notify_all()
