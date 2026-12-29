import json
import threading
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from cicvm import engine


def test_processor_use_is_averaged_over_the_last_minute(monkeypatch):
    now, used = 0.0, 0.0
    vm = object.__new__(engine.Engine)
    vm._usage, vm._samples, vm._usage_lock = {}, deque([(0.0, 0.0)]), threading.Lock()
    vm._stats = SimpleNamespace(cpu_times=lambda: SimpleNamespace(user=used, system=0.0),
                                memory_info=lambda: SimpleNamespace(rss=5 << 20))
    monkeypatch.setattr(engine.time, "monotonic", lambda: now)

    def run(seconds, cores):
        nonlocal now, used
        for _ in range(seconds):
            now, used = now + 1, used + cores
            usage = vm.usage()
        return usage

    assert run(30, 1.0) == {"cores": 1.0, "memory": 5}
    assert run(30, 0.0)["cores"] == 0.5
    assert run(60, 0.2)["cores"] == 0.2
    assert len(vm._samples) <= 62


class Dripping:
    """A monitor socket that takes 10 ms to give each fragment."""

    def __init__(self, clock, fragments):
        self.clock, self.fragments = clock, list(fragments)

    def settimeout(self, seconds):
        assert seconds > 0

    def recv(self, _):
        self.clock[0] += 0.01
        return self.fragments.pop(0)


def test_monitor_time_limit_covers_the_whole_reply(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(engine.time, "monotonic", lambda: clock[0])
    monitor = object.__new__(engine.Monitor)

    monitor._pending = bytearray()
    monitor._socket = Dripping(clock, [b'{"ret', b'urn":"OK"}\r\n'])
    assert monitor._read(0.05) == {"return": "OK"}
    monitor._socket = Dripping(clock, [b'{"event":"STOP"}\n'] * 20 + [b'{"return":""}\n'])
    with pytest.raises(TimeoutError):
        monitor._read(0.05)


def test_qmp_negotiates_and_skips_events_between_and_inside_reads():
    sock = Mock()
    sock.recv.side_effect = [
        b'{"QMP":{"version":{}}}\r\n', b'{"return":{}}\n{"event":"STOP"}\n',
        b'{"event":"RES', b'UME"}\r\n{"return":"cic_e2p: OK set 8192\\r\\n"}\r\n',
        b'{"error":{"desc":"no such device"}}\n',
    ]
    monitor = engine.Monitor(sock)
    command = "cic_e2p set 0x0 " + "ff" * 8192
    assert monitor.checked(command) == "cic_e2p: OK set 8192"
    assert [json.loads(c.args[0]) for c in sock.sendall.call_args_list] == [
        {"execute": "qmp_capabilities", "arguments": {}},
        {"execute": "human-monitor-command", "arguments": {"command-line": command}},
    ]
    with pytest.raises(engine.EngineError, match="no such device"):
        monitor("device_del missing")


def test_drive_add_quotes_the_options_and_escapes_the_image_name():
    monitor = Mock(return_value="OK")
    engine.Monitor.add_drive(monitor, "stick1-image", Path("test images/a,b.img"))
    monitor.assert_called_once_with('drive_add 0 "if=none,id=stick1-image,file=test images/a,,b.img,format=raw"')


@pytest.mark.parametrize("reply", ["Error: image locked", "drive_add: invalid arguments\nTry help", ""])
def test_drive_add_reports_an_error_before_waiting_for_a_mount(reply):
    with pytest.raises(engine.EngineError):
        engine.Monitor.add_drive(Mock(return_value=reply), "stick1-image", Path("unreadable.img"))


@pytest.mark.parametrize("greeting", [b"", b"not-json\n", b"{}\n", b"[]\n"])
def test_invalid_qmp_greeting_closes_socket(greeting):
    sock = Mock()
    sock.recv.return_value = greeting
    with pytest.raises(engine.EngineError):
        engine.Monitor(sock)
    sock.close.assert_called_once()


def test_timed_out_qmp_reply_cannot_reach_the_next_command():
    sock = Mock()
    sock.recv.side_effect = [b'{"QMP":{}}\n', b'{"return":{}}\n', TimeoutError()]
    monitor = engine.Monitor(sock)
    with pytest.raises(engine.EngineError, match="did not answer stop"):
        monitor("stop")
    sock.close.assert_called_once()


def test_an_engine_that_stops_at_once_is_not_waited_for():
    dead = object.__new__(engine.Engine)
    dead._process = SimpleNamespace(poll=lambda: 1)
    with engine.socket.create_server((engine.LOOPBACK, 0)) as listener:
        with pytest.raises(engine.EngineError, match="stopped"):
            dead._answer(listener)
