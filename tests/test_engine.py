from collections import deque
from types import SimpleNamespace

from cicvm import engine


def test_processor_use_is_averaged_over_the_last_minute(monkeypatch):
    now, used = 0.0, 0.0
    vm = object.__new__(engine.Engine)
    vm._usage, vm._samples = {}, deque([(0.0, 0.0)])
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
