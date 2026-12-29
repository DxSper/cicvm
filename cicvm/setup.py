"""Install the engine published with this version, and the firmware images."""

from __future__ import annotations

import contextlib
import hashlib
import io
import os
import shutil
import tempfile
import urllib.request
import zipfile
from collections.abc import Iterator
from pathlib import Path

from . import __version__
from .paths import ENGINE_EXE, ENGINE_STAMP, FIRMWARE_FILES, INSTALLING, Paths, SetupError

REPOSITORY = "https://github.com/DxSper/cicvm"
ENGINE_ZIP = "cicvm-engine-windows-x64.zip"


def _download(name: str) -> bytes:
    url = f"{REPOSITORY}/releases/download/v{__version__}/{name}"
    with urllib.request.urlopen(url, timeout=60) as response:
        return response.read()


@contextlib.contextmanager
def _stage(folder: Path) -> Iterator[Path]:
    """Keep the original files until the last replacement succeeds, including the version stamp."""
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / ".cicvm.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            raise SetupError(f"another setup is updating {folder}") from e
        staging = Path(tempfile.mkdtemp(prefix=".cicvm-", dir=folder))
        keep = False
        try:
            yield staging
            files = sorted(staging.iterdir(), key=lambda p: (p.name == ENGINE_STAMP, p.name))
            previous = staging / "previous"
            previous.mkdir()
            marker = folder / INSTALLING
            interrupted = marker.read_bytes() if marker.is_file() else None
            marker.write_text(staging.name)
            moves = []
            try:
                for file in reversed(files):
                    target = folder / file.name
                    if target.is_file():
                        moves.append((target, target.replace(previous / file.name)))
                for file in files:
                    moves.append((file, file.replace(folder / file.name)))
                marker.unlink()
            except BaseException:
                try:
                    for source, target in reversed(moves):
                        target.replace(source)
                    if interrupted is None:
                        marker.unlink(missing_ok=True)
                    else:
                        marker.write_bytes(interrupted)
                except OSError as e:
                    keep = True
                    raise SetupError(f"could not roll back setup, previous files kept in {previous}: {e}") from e
                raise
        finally:
            if not keep:
                shutil.rmtree(staging, ignore_errors=True)


def install_engine(paths: Paths) -> None:
    archive = _download(ENGINE_ZIP)
    expected = _download(ENGINE_ZIP + ".sha256").split()
    if not expected or hashlib.sha256(archive).hexdigest().encode() != expected[0]:
        raise SetupError(f"{ENGINE_ZIP} is damaged, try again")
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as z, _stage(paths.engine.parent) as stage:
            if ENGINE_EXE not in z.namelist() or not z.getinfo(ENGINE_EXE).file_size:
                raise SetupError(f"{ENGINE_ZIP} has no {ENGINE_EXE}")
            for entry in z.infolist():
                if Path(entry.filename).name != entry.filename or entry.filename.startswith("."):
                    raise SetupError(f"{ENGINE_ZIP} has an unexpected layout")
                z.extract(entry, stage)
            (stage / ENGINE_STAMP).write_text(__version__)
    except zipfile.BadZipFile as e:
        raise SetupError(f"{ENGINE_ZIP} is damaged, try again") from e
    except PermissionError as e:
        raise SetupError(f"cannot write {e.filename}: if the engine is in use, run cicvm quit first") from e


def install_firmware(paths: Paths, source: Path) -> None:
    missing = [name for name in FIRMWARE_FILES if not (source / name).is_file()]
    if missing:
        raise SetupError(f"{source} has no {' and no '.join(missing)}")
    for name in FIRMWARE_FILES:
        if not (source / name).stat().st_size:
            raise SetupError(f"{source / name} is empty")
    paths.firmware.mkdir(parents=True, exist_ok=True)
    if source.samefile(paths.firmware):
        if (source / INSTALLING).exists():
            raise SetupError("firmware setup did not finish, select the folder with the original images")
        return
    with _stage(paths.firmware) as stage:
        for name in FIRMWARE_FILES:
            shutil.copy2(source / name, stage / name)
