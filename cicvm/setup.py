"""Install the engine published with this version, and the firmware images."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import shutil
import tempfile
import urllib.request
import zipfile
from collections.abc import Iterator
from pathlib import Path

from . import __version__
from .locks import try_lock
from .paths import ENGINE_EXE, ENGINE_STAMP, FIRMWARE_FILES, FIRMWARE_HISTORY, INSTALLING, Paths, SetupError

REPOSITORY = "https://github.com/DxSper/cicvm"
ENGINE_ZIP = "cicvm-engine-windows-x64.zip"
ENGINE_FILES = json.loads(Path(__file__).with_name("engine_files.json").read_text(encoding="utf-8"))


def _download(name: str) -> bytes:
    url = f"{REPOSITORY}/releases/download/v{__version__}/{name}"
    with urllib.request.urlopen(url, timeout=60) as response:
        return response.read()


@contextlib.contextmanager
def _stage(folder: Path) -> Iterator[Path]:
    """Keep the original files until the last replacement succeeds, including the version stamp."""
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / ".cicvm.lock").open("a+b") as lock:
        if not try_lock(lock):
            raise SetupError(f"another setup is updating {folder}")
        staging = Path(tempfile.mkdtemp(prefix=".cicvm-", dir=folder))
        keep = False
        try:
            yield staging
            files = sorted(staging.iterdir(), key=lambda p: (p.name == ENGINE_STAMP, p.name))
            if not files:
                return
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


def changed_files(folder: Path) -> list[str]:
    """Files missing from the installed engine or different from the wheel's manifest."""
    changed = []
    for name, expected in ENGINE_FILES.items():
        file = folder / name
        if not file.is_file() or file.stat().st_size != expected["size"]:
            changed.append(name)
            continue
        with file.open("rb") as source:
            if hashlib.file_digest(source, "sha256").hexdigest() != expected["sha256"]:
                changed.append(name)
    return changed


def reuse_engine(paths: Paths) -> bool:
    """Keep the original engine files when only the Python package has changed."""
    if not paths.managed_engine or not paths.engine.is_file():
        return False
    folder = paths.engine.parent
    with _stage(folder) as stage:
        if (folder / INSTALLING).exists() or changed_files(folder):
            return False
        if paths.engine_outdated():
            (stage / ENGINE_STAMP).write_text(__version__)
    return True


def install_engine(paths: Paths, source: Path | None = None) -> None:
    """Install the same verified files from a local ZIP or a release download."""
    if not paths.managed_engine:
        raise SetupError(f"setup cannot replace the custom engine at {paths.engine}")
    archive: Path | io.BytesIO
    if source is None:
        data = _download(ENGINE_ZIP)
        expected = _download(ENGINE_ZIP + ".sha256").split()
        if not expected or hashlib.sha256(data).hexdigest().encode() != expected[0]:
            raise SetupError(f"{ENGINE_ZIP} is damaged, try again")
        archive = io.BytesIO(data)
    else:
        archive = source
    name = source or ENGINE_ZIP
    try:
        with zipfile.ZipFile(archive) as z, _stage(paths.engine.parent) as stage:
            if ENGINE_EXE not in z.namelist() or not z.getinfo(ENGINE_EXE).file_size:
                raise SetupError(f"{name} has no {ENGINE_EXE}")
            if sorted(z.namelist()) != sorted(ENGINE_FILES):
                raise SetupError(f"{name} does not contain the expected engine files")
            for entry in z.infolist():
                if entry.file_size != ENGINE_FILES[entry.filename]["size"]:
                    raise SetupError(f"{name} has an unexpected size for {entry.filename}")
                z.extract(entry, stage)
            if changed := changed_files(stage):
                raise SetupError(f"{name} does not match this version of cicvm: {', '.join(changed)}")
            (stage / ENGINE_STAMP).write_text(__version__)
    except (zipfile.BadZipFile, RuntimeError) as e:
        raise SetupError(f"{name} is damaged or unsupported, try again") from e
    except PermissionError as e:
        raise SetupError(f"cannot write {e.filename}: if the engine is in use, run cicvm quit first") from e


def _same_contents(source: Path, installed: Path) -> bool:
    """Compare both images with bounded memory. Copies may have different timestamps."""
    if not installed.is_file() or source.stat().st_size != installed.stat().st_size:
        return False
    left = bytearray(512 << 10)
    right = bytearray(len(left))
    with source.open("rb") as a, installed.open("rb") as b:
        while size := a.readinto(left):
            if size != b.readinto(right) or left != right:
                return False
        return not b.read(1)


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
        repair = (paths.firmware / INSTALLING).exists()
        for name in FIRMWARE_FILES:
            if not repair and _same_contents(source / name, paths.firmware / name):
                continue  # preserve the installed timestamp and its snapshots
            shutil.copy2(source / name, stage / name)
        # Record the outgoing pair before replacing either image. If a later
        # install has the same sizes and timestamps, its contents decide which
        # snapshots are compatible. Commit this record with both images.
        if not repair and any(stage.iterdir()) and paths.ifs.is_file() and paths.flash.is_file():
            history = paths.firmware_history()
            stamp = paths.firmware_stamp()
            if stamp not in history:
                history[stamp] = paths.firmware_digest()
                (stage / FIRMWARE_HISTORY).write_text(json.dumps(history), encoding="utf-8")
