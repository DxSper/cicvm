import hashlib
import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from cicvm import __version__, cli, setup
from cicvm.paths import ENGINE_EXE, ENGINE_STAMP, INSTALLING, Paths, SetupError


@pytest.fixture
def paths(tmp_path):
    return Paths(tmp_path, tmp_path / "engine" / ENGINE_EXE, tmp_path / "firmware")


@pytest.fixture
def release(monkeypatch):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr(ENGINE_EXE, b"new")
    files = {setup.ENGINE_ZIP: archive.getvalue(),
             setup.ENGINE_ZIP + ".sha256": hashlib.sha256(archive.getvalue()).hexdigest().encode() + b"  x\n"}
    monkeypatch.setattr(setup, "_download", files.__getitem__)
    return files


def test_engine_of_another_version_is_replaced(paths, release):
    paths.engine.parent.mkdir()
    paths.engine.write_bytes(b"old")
    assert paths.engine_outdated()
    paths.engine.with_name(ENGINE_STAMP).write_text("0.9")
    assert "cicvm setup" in paths.problems()[0]

    setup.install_engine(paths)
    assert paths.engine.read_bytes() == b"new"
    assert paths.engine.with_name(ENGINE_STAMP).read_text() == __version__
    assert not paths.engine_outdated()


def test_engine_chosen_by_the_user_has_no_version(tmp_path):
    assert not Paths(tmp_path, tmp_path / "mine" / ENGINE_EXE, tmp_path).engine_outdated()


def test_json_setup_is_one_result_even_when_it_downloads_the_engine(paths, release, monkeypatch, capsys):
    monkeypatch.setattr(Paths, "locate", lambda: paths)
    assert cli.main(["--json", "setup"]) == cli.FAILED
    result = json.loads(capsys.readouterr().out)
    assert not result["ready"] and len(result["problems"]) == 2
    for file in ("ifs.bin", "flash.img"):
        (paths.home / file).write_bytes(b"image")
    assert cli.main(["--json", "setup", str(paths.home)]) == 0
    assert json.loads(capsys.readouterr().out) == {"ready": True, "problems": []}


def test_damaged_engine_is_refused(paths, release):
    release[setup.ENGINE_ZIP] += b"x"
    with pytest.raises(SetupError, match="damaged"):
        setup.install_engine(paths)
    assert not paths.engine.exists()


@pytest.mark.parametrize("files", [{}, {ENGINE_EXE: b""}, {ENGINE_EXE: b"ok", "sub/file": b"nested"}])
def test_wrong_release_archive_leaves_the_previous_engine_alone(paths, release, files):
    paths.engine.parent.mkdir()
    paths.engine.write_bytes(b"old engine")
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    release[setup.ENGINE_ZIP] = archive.getvalue()
    release[setup.ENGINE_ZIP + ".sha256"] = hashlib.sha256(archive.getvalue()).hexdigest().encode()
    with pytest.raises(SetupError):
        setup.install_engine(paths)
    assert paths.engine.read_bytes() == b"old engine"


def test_unreadable_version_and_incomplete_engine_can_be_repaired(paths, release):
    setup.install_engine(paths)
    paths.engine.with_name(ENGINE_STAMP).write_bytes(b"\xff")
    assert paths.engine_outdated()
    setup.install_engine(paths)
    paths.engine.write_bytes(b"")
    assert paths.engine_outdated()
    setup.install_engine(paths)
    assert not paths.engine_outdated()


@pytest.mark.parametrize("checksum", [b"", b"   ", b"not a checksum", b"\xff"])
def test_missing_or_unreadable_checksum_is_a_setup_error(paths, release, checksum):
    release[setup.ENGINE_ZIP + ".sha256"] = checksum
    with pytest.raises(SetupError, match="damaged"):
        setup.install_engine(paths)
    assert not paths.engine.exists()


def fail_once(monkeypatch, file):
    replace = Path.replace
    fired = False

    def replace_one(source, target):
        nonlocal fired
        if target == file and not fired:
            fired = True
            raise PermissionError("locked")
        return replace(source, target)

    monkeypatch.setattr(Path, "replace", replace_one)


def test_failed_engine_update_restores_files_and_version(paths, release, monkeypatch):
    paths.engine.parent.mkdir()
    paths.engine.write_bytes(b"old engine")
    stamp = paths.engine.with_name(ENGINE_STAMP)
    stamp.write_text("0.9")
    fail_once(monkeypatch, stamp)
    with pytest.raises(SetupError):
        setup.install_engine(paths)
    assert paths.engine.read_bytes() == b"old engine"
    assert stamp.read_text() == "0.9"


@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize("locked", ["ifs.bin", "flash.img"])
def test_firmware_pair_is_installed_together(paths, monkeypatch, existing, locked):
    source = paths.home / "source"
    source.mkdir()
    paths.firmware.mkdir()
    keep = paths.firmware / "notes"
    keep.write_text("private")
    for file in (paths.ifs, paths.flash):
        if existing:
            file.write_bytes(b"old")
        (source / file.name).write_bytes(b"new")
    fail_once(monkeypatch, paths.firmware / locked)
    with pytest.raises((OSError, SetupError), match="locked"):
        setup.install_firmware(paths, source)
    for file in (paths.ifs, paths.flash):
        if existing:
            assert file.read_bytes() == b"old"
        else:
            assert not file.exists()
    setup.install_firmware(paths, source)
    assert paths.ifs.read_bytes() == paths.flash.read_bytes() == b"new"
    assert keep.read_text() == "private"


def test_interrupted_setup_requires_the_originals_and_a_successful_retry(paths, monkeypatch, release):
    setup.install_engine(paths)
    paths.firmware.mkdir()
    for file in (paths.ifs, paths.flash):
        file.write_bytes(b"old")
        (paths.home / file.name).write_bytes(b"new")
    marker = paths.firmware / INSTALLING
    marker.write_text("first setup")
    with pytest.raises(SetupError, match="original"):
        setup.install_firmware(paths, paths.firmware)
    fail_once(monkeypatch, paths.ifs)
    with pytest.raises(OSError):
        setup.install_firmware(paths, paths.home)
    with pytest.raises(SetupError, match="did not finish"):
        paths.check()
    assert marker.read_text() == "first setup"
    setup.install_firmware(paths, paths.home)
    assert paths.ifs.read_bytes() == paths.flash.read_bytes() == b"new"
    paths.check()
    paths.flash.write_bytes(b"")
    with pytest.raises(SetupError, match="empty"):
        paths.check()


def test_two_setups_cannot_replace_the_same_folder_at_once(paths):
    with setup._stage(paths.firmware) as stage:
        (stage / "first").write_bytes(b"one")
        with pytest.raises(SetupError, match="another setup"), setup._stage(paths.firmware):
            pytest.fail("another installation is already in progress")
    assert (paths.firmware / "first").read_bytes() == b"one"


def test_empty_firmware_is_refused_before_any_copy(paths):
    (paths.home / "ifs.bin").touch()
    (paths.home / "flash.img").write_bytes(b"new")
    with pytest.raises(SetupError, match="empty"):
        setup.install_firmware(paths, paths.home)
    assert not paths.ifs.exists()
    assert not paths.flash.exists()


def test_only_snapshots_of_other_engines_are_pruned(paths, monkeypatch, capsys):
    monkeypatch.setattr(Paths, "locate", lambda: paths)
    for file in (paths.engine, paths.ifs, paths.flash):
        file.parent.mkdir(exist_ok=True)
        file.write_bytes(b"one")
    paths.engine.with_name(ENGINE_STAMP).write_text(__version__)
    old = paths.snapshots()
    paths.engine.write_bytes(b"two")
    current = paths.snapshots()
    for folder in (old, current):
        folder.mkdir(parents=True)
        (folder / "ready.snap").write_bytes(b"x")

    cli.snap_prune(None, SimpleNamespace(json=True, dry_run=True))
    report = json.loads(capsys.readouterr().out)
    assert report["files"] == sorted(str(file.relative_to(paths.home)) for file in old.iterdir())
    assert (old / "ready.snap").exists()
    cli.snap_prune(None, SimpleNamespace(json=False, dry_run=False))
    assert capsys.readouterr().out == "0 MB freed\n"
    assert not old.exists()
    assert (current / "ready.snap").is_file()


def test_prune_preserves_unrelated_files_and_personal_backups(paths, monkeypatch):
    monkeypatch.setattr(Paths, "locate", lambda: paths)
    for file in (paths.engine, paths.ifs, paths.flash):
        file.parent.mkdir(exist_ok=True)
        file.write_bytes(b"one")
    paths.engine.with_name(ENGINE_STAMP).write_text(__version__)
    old = paths.snapshots()
    old.mkdir(parents=True)
    paths.engine.write_bytes(b"two")
    personal = old.parent / "backups"
    personal.mkdir()
    for name in ("ready.snap", "ready.json", "ready.json.bak", "notes.txt", "other.json"):
        (old / name).touch()
    (personal / "ready.snap").touch()
    cli.snap_prune(None, SimpleNamespace(json=False, dry_run=False))
    assert sorted(p.name for p in old.iterdir()) == ["notes.txt", "other.json"]
    assert (personal / "ready.snap").exists()
