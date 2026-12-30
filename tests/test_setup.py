import hashlib
import io
import json
import os
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from cicvm import __version__, cli, setup
from cicvm.paths import ENGINE_EXE, ENGINE_STAMP, FIRMWARE_HISTORY, INSTALLING, Paths, SetupError


@pytest.fixture
def paths(tmp_path):
    return Paths(tmp_path, tmp_path / "engine" / ENGINE_EXE, tmp_path / "firmware")


def manifest_entry(data):
    return {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


@pytest.fixture
def release(monkeypatch):
    monkeypatch.setattr(setup, "ENGINE_FILES", {ENGINE_EXE: manifest_entry(b"new")})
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


@pytest.mark.parametrize("offline", [[], ["--offline"]])
def test_install_from_a_local_archive_never_downloads(paths, release, monkeypatch, capsys, offline):
    source = paths.home / "my firmware"
    source.mkdir()
    (source / "ifs.bin").write_bytes(b"ifs")
    (source / "flash.img").write_bytes(b"flash")
    bundle = paths.home / "my engine.zip"
    bundle.write_bytes(release[setup.ENGINE_ZIP])
    monkeypatch.setattr(Paths, "locate", lambda: paths)
    monkeypatch.setattr(setup, "_download", lambda name: pytest.fail("unexpected download"))
    assert cli.main(["--json", "setup", str(source), *offline, "--engine-zip", str(bundle)]) == 0
    assert json.loads(capsys.readouterr().out) == {"ready": True, "problems": []}
    assert paths.engine.read_bytes() == b"new"
    assert paths.ifs.read_bytes() == b"ifs" and paths.flash.read_bytes() == b"flash"
    assert cli.main(["setup", "--offline"]) == 0


def test_offline_setup_cannot_fall_back_to_download_or_overwrite_firmware(paths, release, monkeypatch, capsys):
    monkeypatch.setattr(Paths, "locate", lambda: paths)
    monkeypatch.setattr(setup, "_download", lambda name: pytest.fail("unexpected download"))
    assert cli.main(["--json", "setup", str(paths.home), "--offline"]) == cli.FAILED
    assert "--engine-zip" in json.loads(capsys.readouterr().out)["error"]
    assert not paths.engine.exists() and not paths.firmware.exists()


@pytest.mark.parametrize("data", [None, b"wrong size", b"bad"])
def test_a_mismatched_local_archive_preserves_an_existing_engine(paths, release, monkeypatch, capsys, data):
    setup.install_engine(paths)
    bundle = paths.home / "incorrect.zip"
    if data is None:
        bundle.write_bytes(b"broken")
    else:
        with zipfile.ZipFile(bundle, "w") as archive:
            archive.writestr(ENGINE_EXE, data)
    monkeypatch.setattr(Paths, "locate", lambda: paths)
    monkeypatch.setattr(setup, "_download", lambda name: pytest.fail("unexpected download"))
    assert cli.main(["--json", "setup", "--engine-zip", str(bundle)]) == cli.FAILED
    assert "incorrect.zip" in json.loads(capsys.readouterr().out)["error"]
    assert paths.engine.read_bytes() == b"new"
    assert not paths.engine_outdated()


def test_supplied_archive_never_replaces_a_custom_build(paths, release):
    custom = Paths(paths.home, paths.home / "engine.exe", paths.firmware)
    custom.engine.write_bytes(b"mine")
    bundle = paths.home / "release.zip"
    bundle.write_bytes(release[setup.ENGINE_ZIP])
    with pytest.raises(SetupError, match="custom engine"):
        setup.install_engine(custom, bundle)
    assert custom.engine.read_bytes() == b"mine"


def test_offline_upgrade_verifies_all_files_and_only_updates_the_stamp(paths, release, monkeypatch, capsys):
    setup.install_engine(paths)
    stamp = paths.engine.with_name(ENGINE_STAMP)
    stamp.write_text("0.9")
    library = paths.engine.with_name("support.dll")
    library.write_bytes(b"support")
    monkeypatch.setitem(setup.ENGINE_FILES, library.name, manifest_entry(b"support"))
    paths.firmware.mkdir()
    paths.ifs.write_bytes(b"ifs")
    paths.flash.write_bytes(b"flash")
    before = {p: p.stat().st_mtime_ns for p in (paths.engine, library, paths.ifs, paths.flash)}
    original = paths.snapshots()
    monkeypatch.setattr(Paths, "locate", lambda: paths)
    monkeypatch.setattr(setup, "_download", lambda name: pytest.fail(f"unexpected download of {name}"))
    assert cli.main(["setup"]) == 0
    assert capsys.readouterr().out == "ready\n"
    assert stamp.read_text() == __version__
    assert all(p.stat().st_mtime_ns == modified for p, modified in before.items())
    assert paths.snapshots() == original
    library.write_bytes(b"changed")
    assert setup.changed_files(paths.engine.parent) == [library.name]
    assert not setup.reuse_engine(paths)
    library.unlink()
    assert not setup.reuse_engine(paths)


def test_setup_repairs_same_version_corruption_and_preserves_unrelated_files(paths, release, monkeypatch, capsys):
    setup.install_engine(paths)
    paths.engine.write_bytes(b"bad")
    personal = paths.engine.with_name("notes.txt")
    personal.write_text("keep")
    monkeypatch.setattr(Paths, "locate", lambda: paths)
    assert cli.main(["setup"]) == cli.FAILED  # no firmware
    assert "downloading" in capsys.readouterr().out
    assert paths.engine.read_bytes() == b"new"
    assert personal.read_text() == "keep"


def test_offline_doctor_checks_the_bundle_without_a_service_or_a_valid_port(paths, release, monkeypatch, capsys):
    setup.install_engine(paths)
    paths.firmware.mkdir()
    paths.ifs.write_bytes(b"ifs")
    paths.flash.write_bytes(b"flash")
    monkeypatch.setattr(Paths, "locate", lambda: paths)
    monkeypatch.setattr(cli.Client, "ensure_service", lambda self: pytest.fail("tried to start service"))
    monkeypatch.setattr(cli.Client, "health", lambda self: pytest.fail("contacted service"))
    monkeypatch.setenv("CICVM_PORT", "invalid")
    assert cli.main(["--json", "doctor", "--offline"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["engine_changes"] == result["problems"] == []
    paths.engine.write_bytes(b"bad")
    assert cli.main(["--json", "doctor", "--offline"]) == cli.FAILED
    result = json.loads(capsys.readouterr().out)
    assert result["engine_changes"] == [ENGINE_EXE]
    assert "cicvm setup" in result["problems"][0]
    assert paths.engine.read_bytes() == b"bad"
    monkeypatch.setenv("CICVM_PORT", "12345")
    script = paths.home / "check.txt"
    script.write_text("doctor --offline")
    assert cli.main(["play", str(script)]) == cli.FAILED


def test_doctor_checks_the_running_service_version(paths, monkeypatch, capsys):
    monkeypatch.setattr(cli.Client, "ensure_service", lambda self: None)
    monkeypatch.setattr(cli.Client, "health", lambda self: paths.report() | {"version": "0.1", "problems": []})
    assert cli.main(["--json", "doctor"]) == cli.FAILED
    result = json.loads(capsys.readouterr().out)
    assert "service version 0.1" in result["problems"][0]
    assert "cicvm quit" in result["problems"][0]


def test_offline_doctor_leaves_a_custom_engine_alone(paths, monkeypatch, capsys):
    custom = Paths(paths.home, paths.home / "mine.exe", paths.firmware)
    custom.engine.write_bytes(b"local build")
    paths.firmware.mkdir()
    paths.ifs.write_bytes(b"ifs")
    paths.flash.write_bytes(b"flash")
    monkeypatch.setattr(Paths, "locate", lambda: custom)
    assert cli.main(["--json", "doctor", "--offline"]) == 0
    assert "engine_changes" not in json.loads(capsys.readouterr().out)
    custom.engine.write_bytes(b"")
    assert cli.main(["doctor", "--offline"]) == cli.FAILED
    assert "engine is empty" in capsys.readouterr().out


def test_reuse_does_not_clear_a_previous_interruption(paths, release):
    setup.install_engine(paths)
    marker = paths.engine.with_name(INSTALLING)
    marker.write_text("interrupted")
    assert not setup.reuse_engine(paths)
    assert marker.read_text() == "interrupted"
    setup.install_engine(paths)
    assert not marker.exists()


def test_missing_custom_engine_is_not_an_install_destination(paths, monkeypatch, capsys):
    custom = Paths(paths.home, paths.home / "custom" / ENGINE_EXE, paths.firmware)
    monkeypatch.setattr(Paths, "locate", lambda: custom)
    monkeypatch.setattr(setup, "_download", lambda name: pytest.fail("unexpected download"))
    assert cli.main(["setup"]) == cli.FAILED
    assert "engine not found" in capsys.readouterr().out
    assert not custom.engine.parent.exists()


def test_verified_archive_with_wrong_engine_content_is_refused(paths, release, monkeypatch):
    paths.engine.parent.mkdir()
    paths.engine.write_bytes(b"keep")
    monkeypatch.setattr(setup, "ENGINE_FILES", {ENGINE_EXE: manifest_entry(b"old")})
    with pytest.raises(SetupError, match="does not match"):
        setup.install_engine(paths)
    assert paths.engine.read_bytes() == b"keep"
    assert not paths.engine.with_name(ENGINE_STAMP).exists()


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
    assert not (paths.firmware / FIRMWARE_HISTORY).exists()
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


def test_identical_firmware_with_new_timestamps_keeps_snapshots(paths, monkeypatch, release):
    setup.install_engine(paths)
    for name in ("ifs.bin", "flash.img"):
        (paths.home / name).write_bytes(b"identical" * 100_000)
    setup.install_firmware(paths, paths.home)
    original = paths.snapshots()
    before = paths.ifs.stat().st_mtime_ns
    for name in ("ifs.bin", "flash.img"):
        os.utime(paths.home / name, (1_000_000_000, 1_000_000_000))
    monkeypatch.setattr(setup.shutil, "copy2", lambda *args: pytest.fail("unnecessary copy"))
    setup.install_firmware(paths, paths.home)
    assert paths.ifs.stat().st_mtime_ns == before
    assert paths.snapshots() == original


def test_firmware_with_matching_metadata_uses_distinct_snapshot_folders(paths, release):
    setup.install_engine(paths)
    source = paths.home / "source"
    source.mkdir()
    for name in ("ifs.bin", "flash.img"):
        (source / name).write_bytes(bytes(524_288) + b"old")
    setup.install_firmware(paths, source)
    original = paths.snapshots()
    changed = source / "flash.img"
    changed.write_bytes(bytes(524_288) + b"new")
    before = paths.flash.stat()
    os.utime(changed, ns=(before.st_atime_ns, before.st_mtime_ns))
    setup.install_firmware(paths, source)
    assert paths.flash.read_bytes().endswith(b"new")
    alternate = paths.snapshots()
    assert alternate != original
    for ending, expected in ((b"old", original), (b"new", alternate)):
        changed.write_bytes(bytes(524_288) + ending)
        os.utime(changed, ns=(before.st_atime_ns, before.st_mtime_ns))
        setup.install_firmware(paths, source)
        assert paths.snapshots() == expected


@pytest.mark.parametrize("data", ["{", "[]", '{"stamp": true}', '{"stamp": "partial"}'])
def test_damaged_firmware_history_cannot_select_or_prune_snapshots(paths, release, data):
    setup.install_engine(paths)
    paths.firmware.mkdir()
    paths.ifs.write_bytes(b"ifs")
    paths.flash.write_bytes(b"flash")
    original = paths.snapshots()
    original.mkdir(parents=True)
    (original / "ready.snap").touch()
    (paths.firmware / FIRMWARE_HISTORY).write_text(data)
    assert "damaged firmware history" in paths.problems()[0]
    with pytest.raises(SetupError, match="damaged firmware history"):
        paths.snapshots()
    with pytest.raises(SetupError, match="damaged firmware history"):
        paths.stale_snapshots()
    assert (original / "ready.snap").is_file()


def test_empty_firmware_is_refused_before_any_copy(paths):
    (paths.home / "ifs.bin").touch()
    (paths.home / "flash.img").write_bytes(b"new")
    with pytest.raises(SetupError, match="empty"):
        setup.install_firmware(paths, paths.home)
    assert not paths.ifs.exists()
    assert not paths.flash.exists()


def test_streamed_engine_hash_preserves_the_snapshot_folder(paths, monkeypatch):
    from cicvm.paths import CAR, FIRMWARE_FILES

    paths.engine.parent.mkdir()
    paths.firmware.mkdir()
    paths.engine.write_bytes(b"engine" * 150_000)
    paths.ifs.write_bytes(b"ifs")
    paths.flash.write_bytes(b"flash")
    digest = hashlib.sha256(paths.engine.read_bytes())
    digest.update(f"car {CAR}".encode())
    for name in FIRMWARE_FILES:
        info = (paths.firmware / name).stat()
        digest.update(f"{name} {info.st_size} {info.st_mtime_ns}".encode())
    monkeypatch.setattr(Path, "read_bytes", lambda self: pytest.fail("whole file read"))
    assert paths.snapshots() == paths.home / "snapshots" / digest.hexdigest()[:12]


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
