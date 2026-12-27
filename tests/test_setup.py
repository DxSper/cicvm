import hashlib
import io
import zipfile

import pytest

from cicvm import __version__, setup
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
