"""The CIC's system log, read by byte offset."""

from __future__ import annotations

import re
import time
from pathlib import Path

CHUNK = 1 << 20
READY = b"PHMIWrapper::HMIReady"
SETTLED = b"'DONE' 'nice'"     # end of check_metrics.sh, the last job of a start
# Landmarks of a start, in order.
BOOT_STEPS = (b"GPS::Loaded", b"PSystemWrapper::IFS2Loaded", b"NDR::Loaded",
              b"PApplicationWrapper::HMIApps", b"MtpHmi::Registration complete", READY, SETTLED)


class Console:
    def __init__(self, path: Path):
        self._path = path

    def size(self) -> int:
        try:
            return self._path.stat().st_size
        except OSError:
            return 0

    def _bytes(self, offset: int, limit: int = CHUNK) -> bytes:
        try:
            with open(self._path, "rb") as f:
                f.seek(offset)
                return f.read(limit)
        except OSError:
            return b""

    def read(self, offset: int, limit: int = CHUNK) -> tuple[str, int]:
        """Return (text, offset after it)."""
        data = self._bytes(offset, limit)
        return data.replace(b"\0", b"").decode("latin-1").replace("\r", ""), offset + len(data)

    def tail(self, limit: int) -> tuple[str, int]:
        return self.read(max(0, self.size() - limit), limit)

    def progress(self) -> float:
        """How far a start has come, from 0 to 1."""
        data = self._bytes(0, 1 << 26)
        reached = [i for i, step in enumerate(BOOT_STEPS, 1) if step in data]
        return max(reached, default=0) / len(BOOT_STEPS)

    def wait(self, pattern: str, offset: int, timeout: float, alive=lambda: True) -> tuple[str | None, int]:
        """Return (first matching line, offset after it), or (None, where to resume)."""
        wanted = re.compile(pattern)
        deadline, limit = time.monotonic() + timeout, CHUNK
        while True:
            data = self._bytes(offset, limit)
            whole = data[:data.rfind(b"\n") + 1]
            for raw in whole.splitlines(keepends=True):
                offset += len(raw)
                line = raw.decode("latin-1").strip("\r\n\0")
                if wanted.search(line):
                    return line, offset
            if len(data) == limit:
                limit = CHUNK if whole else 2 * limit       # a line can be longer than CHUNK
                continue
            limit = CHUNK
            if time.monotonic() > deadline or not alive():
                return None, offset
            time.sleep(0.1)
