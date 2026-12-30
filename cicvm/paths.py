"""Where the engine, the firmware images and the working files live."""

from __future__ import annotations

import hashlib
import json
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
FIRMWARE_HISTORY = ".cicvm-firmware.json"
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

    @property
    def managed_engine(self) -> bool:
        """Only the engine in the installation directory belongs to setup."""
        return self.engine == self.home / "engine" / ENGINE_EXE

    def engine_outdated(self) -> bool:
        if not self.managed_engine:
            return False
        stamp = self.engine.with_name(ENGINE_STAMP)
        return (not self.engine.is_file() or self.engine.with_name(INSTALLING).exists() or not stamp.is_file()
                or stamp.read_bytes().strip() != __version__.encode() or not self.engine.stat().st_size)

    def problems(self) -> list[str]:
        missing = []
        if not self.engine.is_file():
            missing.append(f"engine not found: {self.engine}")
        elif not self.engine.stat().st_size:
            missing.append(f"engine is empty: {self.engine}")
        elif self.engine_outdated():
            missing.append("the engine comes from another version: run cicvm quit, then cicvm setup")
        for file in (self.ifs, self.flash):
            if not file.is_file():
                missing.append(f"firmware file not found: {file}")
            elif not file.stat().st_size:
                missing.append(f"firmware file is empty: {file}")
        if (self.firmware / INSTALLING).exists():
            missing.append("firmware setup did not finish: run cicvm setup again with the original images")
        try:
            self.firmware_history()
        except SetupError as e:
            missing.append(str(e))
        return missing

    def report(self) -> dict:
        """Installation information common to local checks and the service."""
        return {"version": __version__, "problems": self.problems(), "engine": str(self.engine.absolute()),
                "firmware": str(self.firmware.absolute()), "home": str(self.home.absolute())}

    def check(self) -> None:
        if problems := self.problems():
            raise SetupError("; ".join(problems))

    def snapshots(self) -> Path:
        """Snapshots only fit the engine, the firmware and the car they were taken with."""
        with self.engine.open("rb") as source:
            digest = hashlib.file_digest(source, "sha256")
        digest.update(f"car {CAR}".encode())
        stamp = self.firmware_stamp()
        digest.update(stamp.encode())
        # Older versions used just file sizes and dates. Keep that folder for
        # the original pair, even after switching away and back.
        original = self.firmware_history().get(stamp)
        if original is not None and (current := self.firmware_digest()) != original:
            digest.update(current.encode())
        return self.home / "snapshots" / digest.hexdigest()[:12]

    def firmware_stamp(self) -> str:
        parts = []
        for name in FIRMWARE_FILES:
            info = (self.firmware / name).stat()
            parts.append(f"{name} {info.st_size} {info.st_mtime_ns}")
        return "".join(parts)

    def firmware_digest(self) -> str:
        digest = hashlib.sha256()
        for name in FIRMWARE_FILES:
            with (self.firmware / name).open("rb") as source:
                digest.update(hashlib.file_digest(source, "sha256").digest())
        return digest.hexdigest()

    def firmware_history(self) -> dict[str, str]:
        """Original contents of previously replaced pairs, keyed by their legacy stamp."""
        file = self.firmware / FIRMWARE_HISTORY
        try:
            history = json.loads(file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except ValueError:
            history = None
        if not isinstance(history, dict) or not all(
                isinstance(v, str) and re.fullmatch("[a-f0-9]{64}", v) for v in history.values()):
            raise SetupError(f"cannot identify compatible snapshots: damaged firmware history at {file}")
        return history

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
