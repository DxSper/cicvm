"""The two files of a snapshot. Check them before asking the engine to replace a running VM."""

from __future__ import annotations

import hashlib
import json
import struct
from pathlib import Path

from .car import Car
from .storage import EEPROM_SIZE


def identity(file: Path) -> tuple | None:
    """A quick change check for the snapshot already held in memory."""
    try:
        stats = file.stat(), file.with_suffix(".json").stat()
    except FileNotFoundError:
        return None
    return tuple((s.st_ino, s.st_size, s.st_mtime_ns) for s in stats)


def _checksum(file: Path, state: dict) -> str:
    with file.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256")
    digest.update(json.dumps(state, sort_keys=True, allow_nan=False).encode())
    return digest.hexdigest()


def write(file: Path, metadata: Path, car: list, storage: dict | None) -> None:
    state = {"car": car, "storage": storage, "mtime_ns": file.stat().st_mtime_ns}
    state["sha256"] = _checksum(file, state)
    metadata.write_text(json.dumps(state), encoding="utf-8")


def _check_legacy(file: Path, stamp: int | None) -> None:
    """Before 1.14.2 there was no checksum. Check the layout written by cic_snap.c."""
    info = file.stat()
    if stamp is not None and info.st_mtime_ns != stamp:
        raise ValueError("the engine state and metadata are from different saves")
    with file.open("rb") as stream:
        magic, size = struct.unpack("<8sQ", stream.read(16))
        if magic != b"CICSNAP2" or size > 256 << 20:
            raise ValueError("invalid snapshot header")
        stream.seek(size, 1)
        blocks, = struct.unpack("<I", stream.read(4))
        if not 1 <= blocks <= 16:
            raise ValueError("invalid RAM block count")
        for _ in range(blocks):
            stream.seek(64, 1)
            pages, = struct.unpack("<I", stream.read(4))
            stream.seek(4 * pages, 1)
        used, = struct.unpack("<I", stream.read(4))
        if stream.tell() + used * 4096 != info.st_size:
            raise ValueError("wrong snapshot size")


def _read(file: Path, metadata: Path) -> dict:
    state = json.loads(metadata.read_text(encoding="utf-8"))
    Car.decode_state(state["car"])
    if (storage := state.get("storage")) is not None:
        files = storage["files"]
        if not isinstance(files, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in files.items()):
            raise ValueError("invalid file list")
        if len(bytes.fromhex(storage["eeprom"])) != EEPROM_SIZE:
            raise ValueError("wrong EEPROM size")
    if "sha256" in state:
        expected = state.pop("sha256")
        if expected != _checksum(file, state):
            raise ValueError("snapshot checksum mismatch")
        state["sha256"] = expected
    else:
        _check_legacy(file, state.get("mtime_ns"))
    return state


def read(file: Path) -> tuple[dict, bool]:
    """A failed or interrupted replacement can leave the matching metadata in the backup."""
    metadata = file.with_suffix(".json")
    try:
        return _read(file, metadata), False
    except (OSError, ValueError, TypeError, KeyError, OverflowError, struct.error):
        backup = file.with_suffix(".json.bak")
        if not backup.is_file():
            raise
        state = _read(file, backup)
        if "sha256" not in state and "mtime_ns" not in state and metadata.exists():
            raise ValueError("cannot identify the previous snapshot")
        return state, True
