"""An empty hard disk for the CIC: six partitions, five of them with an empty QNX6 file system.

The format is described in the Linux sources, `include/linux/qnx6_fs.h`.
"""

from __future__ import annotations

import os
import struct
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO

SIZE_MB = 128
SECTOR = 512
TRACK = 63                              # partitions are aligned on it
CYLINDER = 16 * TRACK
QNX6, EXTENDED = 77, 5
# In the order of the CIC's /etc/hddmgr.conf, after /mnt/hbnavi.
MOUNTS = ("/mnt/hbcddb", "/mnt/hbdata", "/mnt/hbuser", "/mnt/hbmedia", "/mnt/hbdebug")
PRIMARY = 3                             # partitions outside the extended one

BLOCK = 1024
SUPERBLOCK, BLOCKS = 0x2000, 0x3000     # offsets in a partition; a second superblock follows the blocks
MAGIC = 0x68191122
NONE = 0xFFFFFFFF
INODE = 128                             # bytes
IN_USE = 1
BLOCKS_PER_INODE = 8


def size_image(stream: BinaryIO, size: int) -> None:
    """Set the capacity of a new, empty disk image. Leave unused space unallocated where possible."""
    if os.name == "nt":
        import ctypes
        import msvcrt

        handle = ctypes.c_void_p(msvcrt.get_osfhandle(stream.fileno()))
        returned = ctypes.c_ulong()
        # FSCTL_SET_SPARSE is optional. Volumes without sparse files still get the same bytes.
        ctypes.windll.kernel32.DeviceIoControl(handle, 0x900C4, None, 0, None, 0, ctypes.byref(returned), None)
    stream.seek(size - 1)
    stream.write(b"\0")
    stream.seek(0)


def _crc(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte << 24
        for _ in range(8):
            crc = (crc << 1 ^ (0x04C11DB7 if crc & 0x80000000 else 0)) & 0xFFFFFFFF
    return crc


def _root(size: int, pointers: list[int], levels: int = 0) -> bytes:
    """Where a system file is, in a superblock."""
    return struct.pack("<Q16I", size, *pointers, *[NONE] * (16 - len(pointers))) + bytes([levels, 1]) + bytes(6)


def _inode(mode: int, links: int, block: int) -> bytes:
    """A directory of one block."""
    inode = struct.pack("<Q6IHH16I", BLOCK, 0, 0, 0, 0, 0, 0, mode, links, block, *[NONE] * 15) + bytes([0, IN_USE])
    return inode.ljust(INODE, b"\0")


def _entry(inode: int, name: bytes) -> bytes:
    return struct.pack("<IB27s", inode, len(name), name)


def _filesystem(size: int, volume: int) -> Iterator[tuple[int, bytes]]:
    """Block 0 on: the block bitmap, the table of pointers to the inodes, the inodes, the directories."""
    count = (size - BLOCKS - (BLOCKS - SUPERBLOCK)) // BLOCK // 32 * 32
    inodes = -(-count // BLOCKS_PER_INODE // 8) * 8
    bitmap_blocks = -(-count // (8 * BLOCK))
    inode_blocks = -(-inodes * INODE // BLOCK)
    table_blocks = -(-inode_blocks // (BLOCK // 4))
    table = bitmap_blocks
    first_inode = table + table_blocks
    end = first_inode + inode_blocks
    root = 2 * end                      # the driver writes its next bitmap and inodes in between
    boot = root + 1
    used = boot + 1

    def block(number: int, data: bytes) -> tuple[int, bytes]:
        return BLOCKS + number * BLOCK, data

    bits = (1 << used) - 1 | (1 << bitmap_blocks * 8 * BLOCK) - (1 << count)    # the ones past the end are taken
    yield block(0, bits.to_bytes(bitmap_blocks * BLOCK, "little"))
    pointers = list(range(first_inode, end))
    pointers += [NONE] * (table_blocks * BLOCK // 4 - len(pointers))
    yield block(table, struct.pack(f"<{len(pointers)}I", *pointers))
    # The driver protects the second inode, which is for .boot: without it, the first file could not be deleted.
    yield block(first_inode, _inode(0o40775, 3, root) + _inode(0o40700, 2, boot))
    yield block(root, _entry(1, b".") + _entry(1, b"..") + _entry(2, b".boot"))
    yield block(boot, _entry(2, b".") + _entry(1, b".."))

    body = struct.pack("<QIIIHH16s6I", 1, 0, 0, 0x100, 4, 3, volume.to_bytes(16, "little"),
                       BLOCK, inodes, inodes - 2, count, count - used, 1)
    body += _root(inodes * INODE, list(range(table, first_inode)), 1) + _root(-(-count // 8), list(range(table)))
    body += _root(0, []) + _root(0, [])
    body = body.ljust(SECTOR - 8, b"\0")
    superblock = struct.pack("<II", MAGIC, _crc(body)) + body
    for start in (SUPERBLOCK, BLOCKS + count * BLOCK):
        yield start, superblock


def _table(*entries: tuple[int, int, int]) -> bytes:
    """A sector of partitions: (type, first sector, sectors)."""
    any_chs = b"\xfe\xff\xff"
    rows = b"".join(struct.pack("<B3sB3sII", 0, any_chs, kind, any_chs, first, size) for kind, first, size in entries)
    return bytes(446) + rows.ljust(64, b"\0") + b"\x55\xaa"


def partitions() -> tuple[dict[int, bytes], list[tuple[int, int]]]:
    """The partition sectors by address, and (first sector, sectors) of each partition."""
    total = SIZE_MB * 2048
    size = (total // CYLINDER - 1) // len(MOUNTS) * CYLINDER - CYLINDER
    # /mnt/hbnavi stays without a file system: the navigation starts when it is mounted, and crashes without maps.
    found = [(CYLINDER, CYLINDER)]
    while len(found) < PRIMARY:
        found.append((sum(found[-1]), size))
    extended = sum(found[-1])
    sectors = {0: _table(*[(QNX6, *p) for p in found], (EXTENDED, extended, total - extended))}
    at = extended
    while len(found) <= len(MOUNTS):
        found.append((at + CYLINDER, size))
        after = sum(found[-1])
        more = [(EXTENDED, after - extended, CYLINDER + size)] if len(found) <= len(MOUNTS) else []
        sectors[at] = _table((QNX6, CYLINDER, size), *more)
        at = after
    return sectors, found


def _regions() -> Iterator[tuple[int, bytes]]:
    """Only the populated regions of the initial disk, with their byte offsets."""
    sectors, found = partitions()
    for number, data in sectors.items():
        yield number * SECTOR, data
    for volume, (first, size) in enumerate(found[1:], 1):
        for offset, data in _filesystem(size * SECTOR, volume):
            yield first * SECTOR + offset, data


def write(path: Path) -> None:
    """Create the initial disk directly on the host without allocating 128 MiB of RAM."""
    with path.open("wb") as stream:
        size_image(stream, SIZE_MB << 20)
        for offset, data in _regions():
            stream.seek(offset)
            stream.write(data)


def build() -> bytearray:
    image = bytearray(SIZE_MB << 20)
    for offset, data in _regions():
        image[offset:offset + len(data)] = data
    return image
