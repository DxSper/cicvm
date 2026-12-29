import hashlib
import io
import zipfile
from types import SimpleNamespace

import pytest

from cicvm import __version__, cli, setup
from cicvm.paths import ENGINE_EXE, ENGINE_STAMP, Paths, SetupError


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


def test_damaged_engine_is_refused(paths, release):
    release[setup.ENGINE_ZIP] += b"x"
    with pytest.raises(SetupError, match="damaged"):
        setup.install_engine(paths)
    assert not paths.engine.exists()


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

    cli.snap_prune(None, SimpleNamespace(json=False))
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
    cli.snap_prune(None, SimpleNamespace(json=False))
    assert sorted(p.name for p in old.iterdir()) == ["notes.txt", "other.json"]
    assert (personal / "ready.snap").exists()
