"""A lock that several readers can hold at once."""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Iterator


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
