from types import SimpleNamespace

import pytest
from PIL import Image

from cicvm import cli
from cicvm.client import Client


@pytest.fixture
def vm(monkeypatch):
    calls = []
    monkeypatch.setattr(Client, "ensure_service", lambda self: None)
    monkeypatch.setattr(Client, "log", lambda self, start=0: ("x" * (100 - start), 100))
    monkeypatch.setattr(Client, "press", lambda self, key, hold=0.1: calls.append(key))
    monkeypatch.setattr(Client, "wait", lambda self, pattern, start, timeout: calls.append((pattern, start))
                        or ((None, start) if pattern == "never" else ("line", start + 50)))
    return SimpleNamespace(calls=calls)


def play(tmp_path, text: str) -> int:
    script = tmp_path / "script"
    script.write_text(text, encoding="utf-8")
    return cli.main(["play", str(script)])


def test_a_script_waits_from_where_the_last_wait_ended(vm, tmp_path):
    assert play(tmp_path, "# a comment\nkey menu\nwait 'a b' -t 5\n\nsleep 0\nwait c\n") == 0
    assert vm.calls == ["menu", ("a b", 100), ("c", 150)]


def test_a_script_stops_at_the_first_failure(vm, tmp_path):
    assert play(tmp_path, "wait never\nkey menu\n") == cli.NO_MATCH
    assert vm.calls == [("never", 100)]


@pytest.mark.parametrize("line", ["key nothing", "sleep", "sleep long", "play other", "wait 'open"])
def test_a_wrong_script_does_nothing(vm, tmp_path, capsys, line):
    assert play(tmp_path, f"key menu\n{line}\n") == cli.FAILED
    assert not vm.calls
    assert f"script:2: {line}" in capsys.readouterr().err


def test_expect_compares_a_region(vm, tmp_path, monkeypatch):
    shown, wanted = Image.new("RGB", (8, 4)), Image.new("RGB", (8, 4))
    shown.putpixel((0, 0), (0, 9, 0))
    for name, image in (("shown.png", shown), ("wanted.png", wanted)):
        image.save(tmp_path / name)
    monkeypatch.setattr(Client, "screenshot", lambda self: (tmp_path / "shown.png").read_bytes())
    command = ["expect", str(tmp_path / "wanted.png"), "-t", "0"]
    assert cli.main(command) == cli.NO_MATCH
    assert cli.main([*command, "--tolerance", "9"]) == 0
    assert cli.main([*command, "--region", "1,0,7,4"]) == 0
