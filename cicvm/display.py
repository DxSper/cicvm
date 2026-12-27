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
        self._lock = threading.Lock()
        self._image: Image.Image | None = None
        self._jpeg = b""
        self.sequence = -1

    def refresh(self) -> int:
        """Load a newer frame if there is one, and return its sequence number."""
        with self._lock:
            for _ in range(3):
                try:
                    with open(self._path, "rb") as f:
                        head = f.read(HEADER.size)
                        magic, sequence, width, height = HEADER.unpack(head)
                        if magic != MAGIC or sequence == self.sequence:
                            break
                        pixels = f.read(width * height * 3)
                        f.seek(0)
                        if len(pixels) < width * height * 3 or f.read(HEADER.size) != head:
                            continue
                except (OSError, struct.error):
                    break
                self._image = Image.frombytes("RGB", (width, height), pixels)
                self._jpeg = b""
                self.sequence = sequence
                break
            return self.sequence

    def png(self) -> bytes | None:
        self.refresh()
        return self._encode("PNG") if self._image else None

    def jpeg(self) -> bytes:
        with self._lock:
            if self._image and not self._jpeg:
                self._jpeg = self._encode("JPEG", quality=90, subsampling=0)
            return self._jpeg

    def _encode(self, kind: str, **options) -> bytes:
        out = io.BytesIO()
        self._image.save(out, kind, **options)
        return out.getvalue()
