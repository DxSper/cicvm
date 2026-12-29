"""FAT disk images: build one from a folder, and read files back from one.

Nothing is mounted, so no administrator rights are needed.
"""

from __future__ import annotations

import shutil
import struct
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from . import disk

SECTOR = 512
PARTITION_START = 64            # sectors
ROOT_ENTRIES = 512
MIN_IMAGE = 64 << 20
MAX_IMAGE = 2 << 30             # FAT16 limit
MAX_CLUSTERS = 65524
MAX_ENTRIES = 20_000
LABEL = b"CICVM      "
FAT_PARTITIONS = {0x01, 0x04, 0x06, 0x0B, 0x0C, 0x0E}
DIRECTORY, ARCHIVE, VOLUME, LONG_NAME = 0x10, 0x20, 0x08, 0x0F


class FatError(Exception):
    pass


def _checksum(short: bytes) -> int:
    total = 0
    for byte in short:
        total = (((total & 1) << 7) + (total >> 1) + byte) & 0xFF
    return total


class _Writer:
    """Write the file data first, then fill in the FAT and root directory."""

    def __init__(self, size: int, stream: BinaryIO, image: Path):
        self.stream = stream
        self.exclude = {Path(stream.name), image}
        self.sectors = size // SECTOR
        volume = self.sectors - PARTITION_START
        self.root_sectors = ROOT_ENTRIES * 32 // SECTOR
        self.per_cluster = 1
        while volume // self.per_cluster > MAX_CLUSTERS:
            self.per_cluster *= 2
        self.fat_sectors = ((volume // self.per_cluster + 2) * 2 + SECTOR - 1) // SECTOR
        self.data_start = 1 + 2 * self.fat_sectors + self.root_sectors
        self.clusters = (volume - self.data_start) // self.per_cluster
        self.cluster_size = self.per_cluster * SECTOR
        self.fat = [0xFFF8, 0xFFFF]

    def allocate(self, size: int) -> int:
        """Allocate a chain and seek to its first cluster (0 for an empty file)."""
        count = -(-size // self.cluster_size)
        if not count:
            return 0
        first = len(self.fat)
        if first + count > self.clusters + 2:
            raise FatError("the folder does not fit in a FAT16 image")
        self.fat.extend(range(first + 1, first + count))
        self.fat.append(0xFFFF)
        offset = (PARTITION_START + self.data_start) * SECTOR + (first - 2) * self.cluster_size
        if first == 2:
            self.stream.seek(offset)
        else:
            self.stream.write(bytes(offset - self.stream.tell()))
        return first

    def directory(self, folder: Path) -> bytes:
        """The entries of `folder`, once everything in it is stored."""
        used: set[bytes] = set()
        suffixes: dict[tuple[str, str], int] = {}
        entries = bytearray()
        for path in sorted(folder.iterdir()):
            if path in self.exclude:
                continue
            short = self._short_name(path.name, used, suffixes)
            if path.is_dir():
                start, size, kind = self._subdirectory(path), 0, DIRECTORY
            else:
                size = path.stat().st_size
                start, kind = self.allocate(size), ARCHIVE
                position = self.stream.tell()
                with path.open("rb") as source:
                    shutil.copyfileobj(source, self.stream, min(size + 1, 1 << 20))
                if self.stream.tell() - position != size:
                    raise FatError(f"file changed size while copying: {path}")
            entries += self._long_name(path.name, short) + self._entry(short, kind, start, size)
        return bytes(entries)

    def _subdirectory(self, folder: Path) -> int:
        body = self.directory(folder)
        # ".." would need the parent, stored later. QNX resolves it without the entry.
        first = self.allocate(64 + len(body))
        dots = self._entry(b".          ", DIRECTORY, first, 0) + self._entry(b"..         ", DIRECTORY, 0, 0)
        self.stream.write(dots)
        self.stream.write(body)
        return first

    @staticmethod
    def _entry(short: bytes, kind: int, start: int, size: int) -> bytes:
        return struct.pack("<11sB14xHI", short, kind, start, size)

    @staticmethod
    def _short_name(name: str, used: set[bytes], suffixes: dict[tuple[str, str], int]) -> bytes:
        def clean(text: str) -> str:
            return "".join(c if c.isascii() and (c.isalnum() or c in "$%'-_@~`!(){}^#&") else "_"
                           for c in text.upper())

        base, dot, extension = name.rpartition(".")
        if not dot or not base:
            base, extension = name, ""
        base, extension = clean(base), clean(extension)[:3].ljust(3)
        if len(base) <= 8 and (encoded := (base.ljust(8) + extension).encode("ascii")) not in used:
            used.add(encoded)
            return encoded
        # All names with the same first six characters and extension try the same numbered aliases.
        key = base[:6], extension
        for n in range(suffixes.get(key, 1), 1_000_000):
            tail = f"~{n}"
            short = (base[:8 - len(tail)] + tail).ljust(8) + extension
            if (encoded := short.encode("ascii")) not in used:
                suffixes[key] = n + 1
                used.add(encoded)
                return encoded
        raise FatError(f"too many names like {name}")

    @staticmethod
    def _long_name(name: str, short: bytes) -> bytes:
        text = name.encode("utf-16-le")
        if len(text) % 26:      # an exact fit has no terminator
            text += b"\0\0"
            text += b"\xff" * (-len(text) % 26)
        parts = [text[i:i + 26] for i in range(0, len(text), 26)]
        entries = []
        for i, part in enumerate(parts, 1):
            order = i | (0x40 if i == len(parts) else 0)
            entries.append(struct.pack("<B10sBBB12sH4s", order, part[:10], LONG_NAME, 0,
                                       _checksum(short), part[10:22], 0, part[22:]))
        return b"".join(reversed(entries))

    def finish(self, root: bytes) -> None:
        root = struct.pack("<11sB20x", LABEL, VOLUME) + root
        if len(root) > ROOT_ENTRIES * 32:
            raise FatError("too many files at the top of the folder")
        volume = self.sectors - PARTITION_START
        boot = struct.pack(
            "<3s8sHBHBHHBHHHIIBxBI11s8s448x2s", b"\xeb\x3c\x90", b"MSWIN4.1", SECTOR,
            self.per_cluster, 1, 2, ROOT_ENTRIES, 0, 0xF8, self.fat_sectors, 63, 255,
            PARTITION_START, volume, 0x80, 0x29, 0x0C1C0C1C, LABEL, b"FAT16   ", b"\x55\xaa")
        partition = struct.pack("<B3sB3sII", 0, b"\xfe\xff\xff", 0x06, b"\xfe\xff\xff",
                                PARTITION_START, volume)
        table = struct.pack(f"<{len(self.fat)}H", *self.fat).ljust(self.fat_sectors * SECTOR, b"\0")
        self.stream.seek(0)
        self.stream.writelines((
            b"\0" * 446, partition, b"\0" * 48, b"\x55\xaa",
            b"\0" * (PARTITION_START - 1) * SECTOR, boot, table, table,
            root.ljust(self.root_sectors * SECTOR, b"\0"),
        ))


def build(folder: Path, image: Path) -> None:
    """Write the contents of `folder` as a FAT16 disk image."""
    folder, image = Path(folder).resolve(), Path(image).resolve()
    if not folder.is_dir():
        raise FatError(f"not a folder: {folder}")
    content = sum(p.stat().st_size for p in folder.rglob("*") if p != image and p.is_file())
    size = MIN_IMAGE
    while size < content * 5 // 4 + (8 << 20):
        size *= 2
    if size > MAX_IMAGE:
        raise FatError("the folder does not fit in a FAT16 image")
    output = tempfile.NamedTemporaryFile(dir=image.parent, prefix=".cicvm-", delete=False)
    partial = Path(output.name)
    try:
        with output:
            disk.size_image(output, size)
            writer = _Writer(size, output, image)
            writer.finish(writer.directory(folder))
        partial.replace(image)
    finally:
        partial.unlink(missing_ok=True)


@dataclass(frozen=True)
class Entry:
    path: str
    size: int
    is_dir: bool
    cluster: int


class Image:
    """Read-only view of the first FAT16 or FAT32 volume of a disk image."""

    def __init__(self, path: Path):
        self._file = open(path, "rb")
        try:
            self._load()
        except (struct.error, TypeError, FatError) as e:
            self._file.close()
            raise FatError(f"no FAT volume in {path}") from e

    def __enter__(self) -> Image:
        return self

    def __exit__(self, *_) -> None:
        self._file.close()

    def _read(self, offset: int, size: int) -> bytes:
        self._file.seek(offset)
        return self._file.read(size)

    @staticmethod
    def _is_volume(sector: bytes) -> bool:
        size, per_cluster = struct.unpack_from("<HB", sector, 11)
        return (size in (512, 1024, 2048, 4096) and per_cluster.bit_count() == 1
                and sector[16] in (1, 2) and sector[510:512] == b"\x55\xaa")

    def _load(self) -> None:
        base, boot = 0, self._read(0, SECTOR)
        if not self._is_volume(boot):
            for i in range(446, 510, 16):
                start, = struct.unpack_from("<I", boot, i + 8)
                if boot[i + 4] in FAT_PARTITIONS and start:
                    base, boot = start * SECTOR, self._read(start * SECTOR, SECTOR)
                    break
            if not self._is_volume(boot):
                raise FatError
        sector, per_cluster, reserved, fats, roots, small = struct.unpack_from("<HBHBHH", boot, 11)
        fat16, = struct.unpack_from("<H", boot, 22)
        large, fat32 = struct.unpack_from("<II", boot, 32)
        fat_sectors, self._wide = fat16 or fat32, not fat16
        data = reserved + fats * fat_sectors + -(-roots * 32 // sector)
        clusters = ((small or large) - data) // per_cluster
        if fat16 and clusters < 4085:
            raise FatError  # FAT12
        self._cluster_size = sector * per_cluster
        self._data = base + data * sector
        width = 4 if self._wide else 2
        table = self._read(base + reserved * sector, min(fat_sectors * sector, (clusters + 2) * width))
        self._table = memoryview(table).cast("I" if self._wide else "H")
        if self._wide:
            self._root = self._chain(struct.unpack_from("<I", boot, 44)[0])
        else:
            self._root = self._read(base + (reserved + fats * fat_sectors) * sector, roots * 32)

    def _chain(self, cluster: int) -> bytes:
        parts, seen = [], set()
        while 2 <= cluster < len(self._table) and cluster not in seen:
            seen.add(cluster)
            parts.append(self._read(self._data + (cluster - 2) * self._cluster_size, self._cluster_size))
            cluster = self._table[cluster] & (0x0FFFFFFF if self._wide else 0xFFFF)
        return b"".join(parts)

    def _directory(self, raw: bytes, parent: str):
        long: dict[int, bytes] = {}
        check = 0
        for i in range(0, len(raw) - 31, 32):
            e = raw[i:i + 32]
            if e[0] == 0:
                return
            if e[0] != 0xE5 and e[11] & 0x3F == LONG_NAME:
                long[e[0] & 0x1F], check = e[1:11] + e[14:26] + e[28:32], e[13]
                continue
            # A long name only counts if it was written for this short entry.
            text = b"".join(long[k] for k in sorted(long)) if check == _checksum(e[:11]) else b""
            long = {}
            if e[0] in (0xE5, ord(".")) or e[11] & VOLUME:
                continue
            base, extension = (part.decode("cp437").rstrip() for part in (e[:8], e[8:11]))
            name = text.decode("utf-16-le", "replace").split("\0")[0] or ".".join(filter(None, (base, extension)))
            high, = struct.unpack_from("<H", e, 20)
            low, size = struct.unpack_from("<HI", e, 26)
            yield Entry(parent + name, size, bool(e[11] & DIRECTORY), low | (high << 16 if self._wide else 0))

    def entries(self) -> list[Entry]:
        """Every file and folder, parents first."""
        found: list[Entry] = []
        pending, visited = [(self._root, "")], set()
        while pending:
            raw, parent = pending.pop(0)
            for entry in self._directory(raw, parent):
                found.append(entry)
                if len(found) > MAX_ENTRIES:
                    raise FatError(f"more than {MAX_ENTRIES} files on the stick")
                if entry.is_dir and entry.cluster not in visited:
                    visited.add(entry.cluster)
                    pending.append((self._chain(entry.cluster), entry.path + "/"))
        return found

    def read(self, name: str) -> bytes:
        wanted = name.replace("\\", "/").strip("/").lower()
        for entry in self.entries():
            if not entry.is_dir and entry.path.lower() == wanted:
                content = self._chain(entry.cluster)[:entry.size]
                if len(content) != entry.size:
                    raise FatError(f"damaged file on the stick: {entry.path}")
                return content
        raise FileNotFoundError(f"no such file on the stick: {name}")
