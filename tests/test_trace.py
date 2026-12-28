import socket
import threading
from types import SimpleNamespace

import pytest

from cicvm import cli
from cicvm.trace import Status, statuses

TRACE = """client connected
\r[HMI=>05:00 0:02:26.900] 0x001 0x0 - (0005) 01 00 00 02 24 ....$
\r[E0:00=>HMI 0:02:26.940] 0x515 0xC - (0011) 00 00 05 16 01 38 1C 0F 0C 07 EA .....8.....
\r[05:00=>HMI 0:02:26.950] 0x221 0xC - (0002) 41 42 AB
\r[EB:01=>HMI 0:02:26.951] 0xC10 0xC - (0000)\x20
\r[E5:01=>HMI 0:02:26.952] 0xC10 0xC - (0007) 01 1D 05 FF FF 1E 00 .......
\r[E5:01=>HMI 0:02:26.953] 0xC10 0xC - (0007) 01 1D 06 00 01 1E 00 .......
\r[05:00=>HMI 0:02:26.954] 0x220 0xC - (0008) 00 00 01 ...
"""


def test_statuses_of_a_trace():
    found = list(statuses(TRACE.splitlines()))
    assert [(s.block, s.function) for s in found] == [
        ((0xE0, 0), 0x515), ((5, 0), 0x221), ((0xEB, 1), 0xC10), ((0xE5, 1), 0xC10), ((0xE5, 1), 0xC10)]
    assert found[0].data == bytes.fromhex("000005160138 1c0f0c07ea")
    assert (found[1].time, found[1].data, found[2].data) == (146.95, b"AB", b"")


def recorder(sent: list):
    return SimpleNamespace(most=lambda *m: sent.append(m[:3]), turn=lambda steps, _: sent.append(steps))


def test_the_time_between_messages_is_kept(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(cli.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(cli.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    times = [5.0, 5.5, 5.4, 8.0, 1.0, 2.0]          # out of order by a little, then a restart of the CIC
    sent = [now[0] for _ in cli.in_time(Status(t, (5, 0), 1, b"") for t in times)]
    assert sent == [100, 100.5, 100.5, 103, 103, 104]


def test_the_knob_turns_across_its_zero():
    sent = []
    cli.imitate(recorder(sent), [Status(0, (0xE5, 1), 0xC10, bytes.fromhex(f"011d05{p:04x}1e00"))
                                 for p in (2, 0xFFFE, 5, 0x4000)], "replay")
    assert sent == [-4, 7, cli.MAX_TURN]


def test_replay_sends_the_messages_and_turns_the_knob(tmp_path):
    file, sent = tmp_path / "drive.log", []
    file.write_text(TRACE, encoding="latin-1")
    vm = recorder(sent)
    cli.replay(vm, SimpleNamespace(file=file, json=False))
    assert sent == [(0xE0, 0, 0x515), (5, 0, 0x221), 2]


@pytest.mark.parametrize("command", ["mirror", "record", "record --all"])
def test_a_real_car_is_only_read(command, tmp_path):
    heard, sent, file = [], [], tmp_path / "drive.log"
    with socket.create_server(("127.0.0.1", 0)) as server:
        def car():
            connection, _ = server.accept()
            with connection:
                connection.sendall(TRACE.encode("latin-1"))
                connection.shutdown(socket.SHUT_WR)
                heard.append(connection.recv(100))

        thread = threading.Thread(target=car)
        thread.start()
        vm = recorder(sent)
        with pytest.raises(OSError, match="closed"):
            action = cli.mirror if command == "mirror" else cli.record
            port = server.getsockname()[1]
            action(vm, SimpleNamespace(host="127.0.0.1", port=port, file=file, all="--all" in command))
        thread.join()
    assert heard == [b""]
    if command == "mirror":
        assert sent == [(0xE0, 0, 0x515), (5, 0, 0x221), 2]
    else:
        assert len(file.read_text(encoding="latin-1").splitlines()) == (8 if "--all" in command else 4)
