import threading
from collections import deque
from types import SimpleNamespace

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

    monitor._socket = Dripping(clock, [b"OK (qe", b"mu) "])
    assert monitor._read(0.05) == b"OK (qemu) "
    monitor._socket = Dripping(clock, [b"x"] * 20 + [b"(qemu) "])
    with pytest.raises(TimeoutError):
        monitor._read(0.05)


def test_an_engine_that_stops_at_once_is_not_waited_for():
    dead = object.__new__(engine.Engine)
    dead._process = SimpleNamespace(poll=lambda: 1)
    with engine.socket.create_server((engine.LOOPBACK, 0)) as listener:
        with pytest.raises(engine.EngineError, match="stopped"):
            dead._answer(listener)
