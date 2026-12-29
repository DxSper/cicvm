import os
from pathlib import Path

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


def test_streamed_image_handles_empty_files_and_cluster_boundaries(tmp_path, monkeypatch):
    root = tmp_path / "folder"
    root.mkdir()
    sizes = [0, 1, 2047, 2048, 2049, (2 << 20) + 1]
    contents = {f"{n}.bin": bytes([i + 1]) * n for i, n in enumerate(sizes)}
    for name, data in contents.items():
        (root / name).write_bytes(data)
    target = tmp_path / "destination.img"
    monkeypatch.setattr(Path, "read_bytes", lambda self: pytest.fail("the writer read a whole file into memory"))
    fat.build(root, target)
    assert target.stat().st_size == fat.MIN_IMAGE
    with fat.Image(target) as volume:
        assert {file.path: volume.read(file.path) for file in volume.entries()} == contents
    with target.open("rb") as stream:
        stream.seek(-1024, os.SEEK_END)
        assert stream.read() == bytes(1024)


def test_output_in_source_folder_does_not_copy_itself(stick):
    before = files(stick)
    image = stick / "output.img"
    for _ in range(2):
        fat.build(stick, image)
        assert image.stat().st_size == fat.MIN_IMAGE
        with fat.Image(image) as volume:
            assert {e.path: volume.read(e.path) for e in volume.entries() if not e.is_dir} == before


@pytest.mark.parametrize("interrupt", [True, False])
def test_short_or_interrupted_copy_keeps_previous_image(tmp_path, monkeypatch, interrupt):
    folder = tmp_path / "input"
    folder.mkdir()
    (folder / "test.bin").write_bytes(b"source")
    image = tmp_path / "stick.img"
    image.write_bytes(b"previous")

    def incomplete(source, output, length):
        output.write(source.read(2))
        if interrupt:
            raise OSError("disk full")

    monkeypatch.setattr(fat.shutil, "copyfileobj", incomplete)
    with pytest.raises(OSError if interrupt else fat.FatError, match="disk full|changed size"):
        fat.build(folder, image)
    assert image.read_bytes() == b"previous"
    assert set(tmp_path.iterdir()) == {folder, image}


def test_names_are_case_insensitive(stick, tmp_path):
    fat.build(stick, tmp_path / "i.img")
    with fat.Image(tmp_path / "i.img") as volume:
        assert volume.read("\\DEEP FOLDER\\deeper\\LEAF.txt") == b"leaf"
        with pytest.raises(FileNotFoundError):
            volume.read("absent")


def test_short_names_never_collide():
    used = set()
    suffixes = {}
    shorts = [fat._Writer._short_name(f"same-prefix-{i}.txt", used, suffixes) for i in range(200)]
    assert len(set(shorts)) == 200
    assert shorts[0] == b"SAME-P~1TXT" and shorts[-1] == b"SAME~200TXT"
    assert all(len(s) == 11 for s in shorts)


def test_short_names_respect_explicit_aliases_and_crossing_decimal_boundaries():
    used, suffixes = set(), {}
    names = ["helloA~1.txt", "hello~10.txt", "helloA-name1.txt", "helloB-name1.txt", "helloA-name1.csv"]
    names += [f"hello{letter}foobar{i}.txt" for i in range(150) for letter in "AB"]
    aliases = [fat._Writer._short_name(name, used, suffixes) for name in names]
    assert aliases[:5] == [b"HELLOA~1TXT", b"HELLO~10TXT", b"HELLOA~2TXT", b"HELLOB~1TXT", b"HELLOA~1CSV"]
    assert len(set(aliases)) == len(names)


def test_rejects_what_is_not_fat(tmp_path):
    (tmp_path / "x.img").write_bytes(os.urandom(4096))
    with pytest.raises(fat.FatError):
        fat.Image(tmp_path / "x.img")
    with pytest.raises(fat.FatError):
        fat.build(tmp_path / "missing", tmp_path / "y.img")
