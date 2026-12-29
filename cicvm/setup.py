"""Install the engine published with this version, and the firmware images."""

from __future__ import annotations

import hashlib
import io
import shutil
import urllib.request
import zipfile
from pathlib import Path

from . import __version__
from .paths import ENGINE_STAMP, FIRMWARE_FILES, Paths, SetupError

REPOSITORY = "https://github.com/DxSper/cicvm"
ENGINE_ZIP = "cicvm-engine-windows-x64.zip"


def _download(name: str) -> bytes:
    url = f"{REPOSITORY}/releases/download/v{__version__}/{name}"
    with urllib.request.urlopen(url, timeout=60) as response:
        return response.read()


def install_engine(paths: Paths) -> None:
    archive = _download(ENGINE_ZIP)
    expected = _download(ENGINE_ZIP + ".sha256").split()[0].decode()
    if hashlib.sha256(archive).hexdigest() != expected:
        raise SetupError(f"{ENGINE_ZIP} is damaged, try again")
    stamp = paths.engine.with_name(ENGINE_STAMP)
    try:
        stamp.unlink(missing_ok=True)       # an interrupted copy must not pass for a complete one
        with zipfile.ZipFile(io.BytesIO(archive)) as z:
            z.extractall(paths.engine.parent)
    except PermissionError as e:
        raise SetupError(f"cannot write {e.filename}: if the engine is in use, run cicvm quit first") from e
    stamp.write_text(__version__)


def install_firmware(paths: Paths, source: Path) -> None:
    missing = [name for name in FIRMWARE_FILES if not (source / name).is_file()]
    if missing:
        raise SetupError(f"{source} has no {' and no '.join(missing)}")
    paths.firmware.mkdir(parents=True, exist_ok=True)
    if source.samefile(paths.firmware):
        return
    parts = {name: paths.firmware / f"{name}.part" for name in FIRMWARE_FILES}
    try:
        for name, part in parts.items():
            shutil.copy2(source / name, part)
        for name, part in parts.items():        # no image is replaced by half of another
            part.replace(paths.firmware / name)
    finally:
        for part in parts.values():
            part.unlink(missing_ok=True)
