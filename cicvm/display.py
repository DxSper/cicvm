"""The framebuffer file the engine keeps up to date."""

from __future__ import annotations

import io
import struct
import threading
from pathlib import Path

from PIL import Image

MAGIC = b"IDFR"
HEADER = struct.Struct("<4s3I16x")


class Display:
    """Keeps the last complete frame. The file is rewritten in place, so a read may be torn."""

    def __init__(self, path: Path):
        self._path = path
        self._lock = threading.RLock()
        self._image: Image.Image | None = None
        self._jpeg = b""
        self._png: bytes | None = None
        self.sequence = -1

    def refresh(self) -> int:
        """Load a newer frame if there is one, and return its sequence number."""
        with self._lock:
            for _ in range(3):
                try:
                    # The second header read must go back to the file, not to
                    # bytes buffered in Python before we read the pixels.
                    with open(self._path, "rb", buffering=0) as f:
                        head = f.read(HEADER.size)
                        magic, sequence, width, height = HEADER.unpack(head)
                        if magic != MAGIC or sequence == self.sequence:
                            break
                        size = width * height * 3
                        if not size or f.seek(0, io.SEEK_END) < HEADER.size + size:
                            break
                        f.seek(HEADER.size)
                        pixels = f.read(size)
                        f.seek(0)
                        if len(pixels) < size or f.read(HEADER.size) != head:
                            continue
                except (OSError, struct.error):
                    break
                self._image = Image.frombytes("RGB", (width, height), pixels)
                self._jpeg = b""
                self._png = None
                self.sequence = sequence
                break
            return self.sequence

    def png(self) -> bytes | None:
        return self.png_frame()[1]

    def png_frame(self) -> tuple[int, bytes | None]:
        """A lossless screenshot, encoded once per frame even with multiple clients."""
        with self._lock:
            sequence = self.refresh()
            if self._image and self._png is None:
                self._png = self._encode("PNG")
            return sequence, self._png

    def next_jpeg(self, after: int) -> tuple[int, bytes | None]:
        """Read a frame number and its JPEG together, skipping unchanged frames."""
        with self._lock:
            sequence = self.refresh()
            return sequence, self.jpeg() if self._image and sequence != after else None

    def jpeg(self) -> bytes:
        with self._lock:
            if self._image and not self._jpeg:
                self._jpeg = self._encode("JPEG", quality=90, subsampling=0)
            return self._jpeg

    def _encode(self, kind: str, **options) -> bytes:
        out = io.BytesIO()
        self._image.save(out, kind, **options)
        return out.getvalue()
