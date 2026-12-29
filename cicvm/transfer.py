"""Short copies through the serial port, using the same tar format as a USB transfer."""

from __future__ import annotations

import contextlib
import gzip
import secrets
import shlex
import zlib
from collections.abc import Iterator
from pathlib import Path, PurePosixPath

from .guest import Shell

SEND_ARCHIVE = 64 << 10       # do not compress a large tree to find out if it will fit
SEND_LIMIT = 512              # compressed bytes
CHUNK = 144                   # five typed characters per byte, plus the shell's markers, below 1024
RECEIVE_LIMIT = 8 << 10       # uncompressed file size


@contextlib.contextmanager
def _scratch(shell: Shell) -> Iterator[str]:
    path = "/dev/shmem/cicvm-" + secrets.token_hex(8)
    try:
        yield path
    finally:
        shell.run(f"rm -f {path} {path}.gz")


@contextlib.contextmanager
def stage(shell: Shell, archive: Path) -> Iterator[str | None]:
    """Provide an intact tar file on the CIC, or None to use USB. Never extract a partial upload."""
    data = gzip.compress(archive.read_bytes(), mtime=0) if archive.stat().st_size <= SEND_ARCHIVE else None
    if data and len(data) <= SEND_LIMIT:
        with _scratch(shell) as path:
            if _send(shell, path, data):
                yield path
                return
    yield None


def _send(shell: Shell, path: str, data: bytes) -> bool:
    for start in range(0, len(data), CHUNK):
        text = "".join(f"\\0{byte:03o}" for byte in data[start:start + CHUNK])
        op = ">>" if start else ">"
        if shell.run(f"print -n '{text}' {op} {path}.gz")[1]:
            return False
    # gzip checks the CRC and length before tar can change the destination.
    return not shell.run(f"gzip -dc < {path}.gz > {path}")[1]


def receive(shell: Shell, archive: Path, source: PurePosixPath) -> bool:
    """Read a small compressed archive. Use USB if gzip fails or the reply is incomplete."""
    parent, name = shlex.quote(str(source.parent)), shlex.quote(source.name)
    with _scratch(shell) as path:
        command = f"tar -czh -b 1 -f {path}.gz -C {parent} -- {name} && cat {path}.gz"
        data, status = shell.run_bytes(command)
    if status:
        return False
    try:
        content = gzip.decompress(data)
    except (OSError, EOFError, zlib.error):
        return False
    if not content:
        return False
    archive.write_bytes(content)
    return True
