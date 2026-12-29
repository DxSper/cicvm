import hashlib
import struct

from cicvm import disk

SUPERBLOCK = struct.Struct("<IIQIIIHH16s6I")


def test_disk_written_directly_matches_the_previous_image(tmp_path):
    image = tmp_path / "empty.img"
    image.write_bytes(b"old contents")
    disk.write(image)
    assert image.stat().st_size == disk.SIZE_MB << 20
    with image.open("rb") as stream:
        result = hashlib.file_digest(stream, "sha256").hexdigest()
    assert result == "859592a41bede9793355d6062a706bd0ec613f63bb11df2e1b12e13778f679a3"


def test_partitions_follow_each_other_and_fit():
    image = disk.build()
    assert len(image) == disk.SIZE_MB << 20
    sectors, found = disk.partitions()
    assert len(found) == len(disk.MOUNTS) + 1
    taken = sorted([(at, 1) for at in sectors] + found)
    assert all(at + size <= after for (at, size), (after, _) in zip(taken, taken[1:]))
    assert sum(taken[-1]) <= len(image) // disk.SECTOR
    assert all(image[(at + 1) * disk.SECTOR - 2:(at + 1) * disk.SECTOR] == b"\x55\xaa" for at in sectors)


def test_file_systems():
    image = disk.build()
    _, ((navigation, size), *found) = disk.partitions()
    assert not any(image[navigation * disk.SECTOR:(navigation + size) * disk.SECTOR])
    for first, size in found:
        part = image[first * disk.SECTOR:(first + size) * disk.SECTOR]
        fields = SUPERBLOCK.unpack_from(part, disk.SUPERBLOCK)
        magic, crc, count, free = fields[0], fields[1], fields[12], fields[13]
        sector = part[disk.SUPERBLOCK:disk.SUPERBLOCK + disk.SECTOR]
        assert (magic, crc) == (disk.MAGIC, disk._crc(sector[8:]))
        second = disk.BLOCKS + count * disk.BLOCK
        assert part[second:second + disk.SECTOR] == sector
        bitmap = int.from_bytes(part[disk.BLOCKS:disk.BLOCKS + -(-count // 8)], "little")
        assert bitmap.bit_count() == count - free


def test_checksum():
    assert disk._crc(b"123456789") == 0x89A1897F      # CRC-32 polynomial, no reflection, starts at 0
