"""Where the engine, the firmware images and the working files live."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent
ENGINE_EXE = "qemu-system-sh4.exe" if os.name == "nt" else "qemu-system-sh4"
FIRMWARE_FILES = ("ifs.bin", "flash.img")


class SetupError(Exception):
    """Something is missing on this computer."""


def _home() -> Path:
    if path := os.environ.get("CICVM_HOME"):
        return Path(path)
    base = os.environ.get("LOCALAPPDATA")
    return Path(base) / "cicvm" if base else Path.home() / ".cicvm"


def _engine() -> Path:
    if path := os.environ.get("CICVM_ENGINE"):
        found = Path(path)
        return found / ENGINE_EXE if found.is_dir() else found
    places = (PACKAGE.parent / "engine" / "dist", _home() / "engine")
    return next((p / ENGINE_EXE for p in places if (p / ENGINE_EXE).is_file()),
                places[-1] / ENGINE_EXE)


@dataclass(frozen=True)
class Paths:
    home: Path
    engine: Path
    firmware: Path

    @classmethod
    def locate(cls) -> Paths:
        home = _home()
        return cls(home, _engine(), Path(os.environ.get("CICVM_FIRMWARE") or home / "firmware"))

    @property
    def ifs(self) -> Path:
        return self.firmware / "ifs.bin"

    @property
    def flash(self) -> Path:
        return self.firmware / "flash.img"

    def problems(self) -> list[str]:
        missing = []
        if not self.engine.is_file():
            missing.append(f"engine not found: {self.engine}")
        missing += [f"firmware file not found: {self.firmware / name}"
                    for name in FIRMWARE_FILES if not (self.firmware / name).is_file()]
        return missing

    def check(self) -> None:
        if problems := self.problems():
            raise SetupError("; ".join(problems))

    def snapshots(self) -> Path:
        """Snapshots only fit the engine and firmware they were taken with."""
        digest = hashlib.sha256(self.engine.read_bytes())
        for name in FIRMWARE_FILES:
            info = (self.firmware / name).stat()
            digest.update(f"{name} {info.st_size} {info.st_mtime_ns}".encode())
        return self.home / "snapshots" / digest.hexdigest()[:12]
