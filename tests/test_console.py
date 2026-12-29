from cicvm import console


def test_a_line_longer_than_a_read(tmp_path, monkeypatch):
    monkeypatch.setattr(console, "CHUNK", 16)
    log = tmp_path / "log"
    log.write_bytes(b"x" * 100 + b"\nready\nafter\n")
    assert console.Console(log).wait("ready", 0, 0) == ("ready", 107)
    assert console.Console(log).wait("never", 0, 0) == (None, 113)
