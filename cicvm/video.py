"""The H.264 stream that the CIC sends to its video decoder, a DM642 chip."""

from __future__ import annotations

import contextlib
import queue
import socket
import struct
import threading
from collections.abc import Iterator

from .engine import connect

FIRST, LAST = 1 << 31, 1 << 30          # of the pieces of a NAL unit, in the length before each piece
START_CODE = b"\0\0\0\1"
PICTURE, KEY_PICTURE, SEQUENCE, PARAMETERS = 1, 5, 7, 8     # NAL unit types
KEPT_BYTES = 64 << 20
VIEWER_UNITS = 5000                     # a viewer further behind is dropped


class Viewer:
    """One reader. It starts at the last key picture, so that it can decode at once."""

    def __init__(self, video: Video, units: list[bytes]):
        self._video = video
        self._queue: queue.Queue[bytes | None] = queue.Queue()
        self.closed = False
        for unit in units:
            self._queue.put(unit)

    def put(self, unit: bytes | None) -> None:
        self._queue.put(unit if self._queue.qsize() < VIEWER_UNITS else None)

    def next(self, timeout: float | None = None) -> bytes | None:
        """The next NAL unit, or None when none came in time or the playback ended (`closed`)."""
        if self.closed:
            return None
        try:
            unit = self._queue.get(timeout=timeout)
        except queue.Empty:
            return None
        if unit is None:
            self.close()
        return unit

    def units(self, first: bytes) -> Iterator[bytes]:
        try:
            yield first
            while unit := self.next():
                yield unit
        finally:
            self.close()

    def close(self) -> None:
        self.closed = True
        self._video.leave(self)


class Video(threading.Thread):
    def __init__(self, port: int):
        super().__init__(daemon=True, name="video")
        self._port = port
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._viewers: list[Viewer] = []
        self._parameters: list[bytes] = []
        self._pictures: list[bytes] = []        # since the last key picture
        self._size = 0
        self._decodable = False
        self._count = 0
        self.start()

    def status(self) -> dict | None:
        return {"pictures": self._count} if self._count else None

    def watch(self) -> Viewer:
        with self._lock:
            viewer = Viewer(self, self._parameters + self._pictures if self._pictures else [])
            self._viewers.append(viewer)
            return viewer

    def leave(self, viewer: Viewer) -> None:
        with self._lock, contextlib.suppress(ValueError):
            self._viewers.remove(viewer)

    def cut(self) -> None:
        """The playback starts, stops or goes back to a snapshot."""
        with self._lock:
            if self._count:
                self._send(None)
            self._pictures, self._decodable, self._count = [], False, 0

    def close(self) -> None:
        self._closed.set()
        with self._lock:
            self._send(None)

    def run(self) -> None:
        with contextlib.suppress(OSError):
            self._receive()
        self.cut()

    def _receive(self) -> None:
        with connect(self._port) as s:
            s.settimeout(0.5)
            unit = None
            while True:
                word, = struct.unpack(">I", self._read(s, 4))
                piece = self._read(s, word & (LAST - 1))
                if not word:
                    self.cut()
                elif word & FIRST:
                    unit = piece
                elif unit is not None:          # else the rest of a unit from before a snapshot
                    unit += piece
                if word & LAST and unit:
                    self._add(unit)
                    unit = None

    def _read(self, s: socket.socket, size: int) -> bytes:
        data = bytearray()
        while len(data) < size:
            if self._closed.is_set():
                raise ConnectionAbortedError
            with contextlib.suppress(TimeoutError):
                some = s.recv(size - len(data))
                if not some:
                    raise ConnectionResetError
                data += some
        return bytes(data)

    def _add(self, unit: bytes) -> None:
        kind, starts_picture = unit[0] & 31, len(unit) > 1 and unit[1] & 0x80
        data = START_CODE + unit
        with self._lock:
            if kind == SEQUENCE:
                self._parameters = [data]
            elif kind == PARAMETERS:
                self._parameters.append(data)
            elif kind == KEY_PICTURE and starts_picture:
                if not self._decodable:
                    for parameters in self._parameters:
                        self._send(parameters)
                self._pictures, self._size, self._decodable = [], 0, True
            if not self._decodable:
                return
            if kind in (PICTURE, KEY_PICTURE):
                self._count += bool(starts_picture)
                self._size += len(data)
                if self._pictures or kind == KEY_PICTURE:
                    self._pictures.append(data)
                if self._size > KEPT_BYTES:     # who comes now waits for the next key picture
                    self._pictures = []
            self._send(data)

    def _send(self, unit: bytes | None) -> None:
        for viewer in self._viewers:
            viewer.put(unit)
