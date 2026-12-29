"""The H.264 stream that the CIC sends to its video decoder, a DM642 chip, and the pictures that come out of it."""

from __future__ import annotations

import contextlib
import queue
import socket
import struct
import threading
import time
from collections.abc import Callable, Iterator

import av

from .loopback import connect

FIRST, LAST = 1 << 31, 1 << 30          # of the pieces of a NAL unit, in the length before each piece
START_CODE = b"\0\0\0\1"
PICTURE, KEY_PICTURE, SEQUENCE, PARAMETERS = 1, 5, 7, 8     # NAL unit types
KEPT_BYTES = 64 << 20
LATE_PICTURE = 0.1                      # seconds between two pictures shown when the decoder is behind
VIEWER_UNITS = 5000                     # a viewer further behind is dropped


class Viewer:
    """One reader. It starts at the last key picture, so that it can decode at once."""

    def __init__(self, video: Video, units: list[bytes]):
        self._video = video
        self._queue: queue.Queue[bytes | None] = queue.Queue()
        self.closed = False
        for unit in units:
            self._queue.put(unit)

    def put(self, unit: bytes | None) -> bool:
        """False when it gets no more: the playback ended, or it reads too slowly."""
        if self._queue.qsize() >= VIEWER_UNITS:
            unit = None
        self._queue.put(unit)
        return unit is not None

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
        self._queue.put(None)           # wakes who waits in next()
        self._video.leave(self)


class Decoder(threading.Thread):
    """Makes the pictures for the display of the CIC. Each picture is expected in one NAL unit."""

    def __init__(self, show: Callable[[bytes], None]):
        super().__init__(daemon=True, name="video decoder")
        self._show = show
        self._queue: queue.Queue[bytes | None] = queue.Queue()
        self._closed = False
        self.start()

    def put(self, unit: bytes) -> None:
        if unit[len(START_CODE)] & 31 in (PICTURE, KEY_PICTURE, SEQUENCE, PARAMETERS):
            self._queue.put(unit)

    def restart(self) -> None:
        self._queue.put(b"")

    def close(self) -> None:
        self._closed = True
        self._queue.put(None)

    def run(self) -> None:
        parameters, context, shown = b"", None, 0.0
        while (unit := self._queue.get()) is not None and not self._closed:
            kind = unit[len(START_CODE)] & 31 if unit else 0
            if not unit:
                context = None
            elif kind == SEQUENCE:
                parameters = unit
            elif kind == PARAMETERS:
                parameters += unit
            elif kind == KEY_PICTURE or context:
                context = context or self._context()
                try:
                    frames = context.decode(av.Packet(parameters + unit if kind == KEY_PICTURE else unit))
                except av.FFmpegError:
                    context = None
                    continue
                now = time.monotonic()
                if frames and (self._queue.empty() or now - shown >= LATE_PICTURE):
                    shown = now
                    self._show(self._picture(frames[-1]))

    @staticmethod
    def _context() -> av.CodecContext:
        context = av.CodecContext.create("h264", "r")
        context.flags |= av.codec.context.Flags.low_delay
        context.thread_count = 1
        return context

    @staticmethod
    def _picture(frame: av.VideoFrame) -> bytes:
        width = frame.width & ~1
        plane = frame.reformat(width=width, format="uyvy422").planes[0]
        pixels, size = memoryview(plane), width * 2
        if plane.line_size != size:
            pixels = b"".join(pixels[y * plane.line_size:][:size] for y in range(frame.height))
        return struct.pack(">II", width, frame.height) + bytes(pixels[:size * frame.height])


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
        self._socket: socket.socket | None = None
        self._decoder = Decoder(self._show)
        self.start()

    def status(self) -> dict | None:
        return {"pictures": self._count} if self._count else None

    def watch(self) -> Viewer:
        with self._lock:
            viewer = Viewer(self, self._parameters + self._pictures if self._pictures else [])
            if self._closed.is_set():
                viewer.put(None)
            else:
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
            self._decoder.restart()

    def close(self) -> None:
        self._closed.set()
        self._decoder.close()
        with self._lock:
            self._send(None)

    def run(self) -> None:
        with contextlib.suppress(OSError):
            self._receive()
        self.cut()
        self.close()        # nobody waits for a picture that cannot come

    def _receive(self) -> None:
        with connect(self._port) as s:
            s.settimeout(0.5)
            self._socket = s
            unit = None
            while True:
                word, = struct.unpack(">I", self._read(s, 4))
                piece = self._read(s, word & (LAST - 1))
                if not word:
                    unit = None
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

    def _show(self, picture: bytes) -> None:
        rest = memoryview(picture)
        with contextlib.suppress(OSError):
            while rest and not self._closed.is_set():
                with contextlib.suppress(TimeoutError):
                    rest = rest[self._socket.send(rest):]

    def _add(self, unit: bytes) -> None:
        kind, starts_picture = unit[0] & 31, len(unit) > 1 and unit[1] & 0x80
        data = START_CODE + unit
        with self._lock:
            self._decoder.put(data)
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
        self._viewers = [viewer for viewer in self._viewers if viewer.put(unit)]
