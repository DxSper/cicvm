"""Where the engine, the firmware images and the working files live."""

from __future__ import annotations

import hashlib
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from . import __version__

PACKAGE = Path(__file__).resolve().parent
VM_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
ENGINE_EXE = "qemu-system-sh4.exe" if os.name == "nt" else "qemu-system-sh4"
ENGINE_STAMP = "VERSION"
INSTALLING = ".cicvm-installing"
FIRMWARE_FILES = ("ifs.bin", "flash.img")
CAR = 2         # goes up when the CIC finds other devices in the car: it only looks for them as it starts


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

    def engine_outdated(self) -> bool:
        """Only setup's own engine has a version: any other one is the user's choice."""
        if self.engine != self.home / "engine" / ENGINE_EXE:
            return False
        stamp = self.engine.with_name(ENGINE_STAMP)
        return (not self.engine.is_file() or self.engine.with_name(INSTALLING).exists() or not stamp.is_file()
                or stamp.read_bytes().strip() != __version__.encode() or not self.engine.stat().st_size)

    def problems(self) -> list[str]:
        missing = []
        if not self.engine.is_file():
            missing.append(f"engine not found: {self.engine}")
        elif self.engine_outdated():
            missing.append("the engine comes from another version: run cicvm quit, then cicvm setup")
        for file in (self.ifs, self.flash):
            if not file.is_file():
                missing.append(f"firmware file not found: {file}")
            elif not file.stat().st_size:
                missing.append(f"firmware file is empty: {file}")
        if (self.firmware / INSTALLING).exists():
            missing.append("firmware setup did not finish: run cicvm setup again with the original images")
        return missing

    def check(self) -> None:
        if problems := self.problems():
            raise SetupError("; ".join(problems))

    def snapshots(self) -> Path:
        """Snapshots only fit the engine, the firmware and the car they were taken with."""
        digest = hashlib.sha256(self.engine.read_bytes())
        digest.update(f"car {CAR}".encode())
        for name in FIRMWARE_FILES:
            info = (self.firmware / name).stat()
            digest.update(f"{name} {info.st_size} {info.st_mtime_ns}".encode())
        return self.home / "snapshots" / digest.hexdigest()[:12]

    def stale_snapshots(self) -> list[Path]:
        """Snapshots of another engine, firmware or car: nothing can load them."""
        current = self.snapshots()
        old = []
        for folder in current.parent.glob("*"):
            if folder == current or not re.fullmatch(r"[a-f0-9]{12}", folder.name):
                continue
            attributes = getattr(folder.lstat(), "st_file_attributes", 0)
            if folder.is_symlink() or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                continue
            for file in folder.glob("*.snap"):
                if file.is_file() and not file.is_symlink():
                    old.append(file)
                    for sidecar in (file.with_suffix(".json"), file.with_suffix(".json.bak")):
                        if sidecar.is_file() and not sidecar.is_symlink():
                            old.append(sidecar)
        return old
