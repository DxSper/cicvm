import os

import pytest

from cicvm import fat


def files(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.fixture
def stick(tmp_path):
    root = tmp_path / "stick"
    (root / "Deep folder" / "deeper").mkdir(parents=True)
    contents = {
        "copie_scr.sh": b"#!/bin/ksh\necho hello\n",
        "README.TXT": b"x",
        "empty": b"",
        "exactly13char": b"13",
        "exactly-26-characters.data": b"26",
        "a long name with.several.dots.bin": os.urandom(5000),
        "a long name with.several.dots.bio": b"near twin",
        "accentué.txt": b"accent",
        "Deep folder/big.bin": os.urandom(300_000),
        "Deep folder/deeper/leaf.txt": b"leaf",
    }
    for name, data in contents.items():
        (root / name).write_bytes(data)
    return root


def test_round_trip(stick, tmp_path):
    image = tmp_path / "stick.img"
    fat.build(stick, image)
    with fat.Image(image) as volume:
        found = {e.path: volume.read(e.path) for e in volume.entries() if not e.is_dir}
        folders = {e.path for e in volume.entries() if e.is_dir}
    assert found == files(stick)
    assert folders == {"Deep folder", "Deep folder/deeper"}


def test_names_are_case_insensitive(stick, tmp_path):
    fat.build(stick, tmp_path / "i.img")
    with fat.Image(tmp_path / "i.img") as volume:
        assert volume.read("\\DEEP FOLDER\\deeper\\LEAF.txt") == b"leaf"
        with pytest.raises(FileNotFoundError):
            volume.read("absent")


def test_short_names_never_collide():
    used = set()
    shorts = [fat._Writer._short_name(f"same-prefix-{i}.txt", used) for i in range(200)]
    assert len(set(shorts)) == 200
    assert all(len(s) == 11 for s in shorts)


def test_rejects_what_is_not_fat(tmp_path):
    (tmp_path / "x.img").write_bytes(os.urandom(4096))
    with pytest.raises(fat.FatError):
        fat.Image(tmp_path / "x.img")
    with pytest.raises(fat.FatError):
        fat.build(tmp_path / "missing", tmp_path / "y.img")
