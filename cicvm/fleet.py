"""The named VMs of this computer, and a record of who did what to them."""

from __future__ import annotations

import contextlib
import itertools
import threading
import time
from collections import deque

from .paths import VM_NAME, Paths
from .vm import VM, VMError

HISTORY = 500


class UnknownVM(VMError):
    pass


class Fleet:
    def __init__(self, paths: Paths):
        self.paths = paths
        self._vms: dict[str, VM] = {}
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self._activity: deque[dict] = deque(maxlen=HISTORY)
        self.activity_revision = 0

    def list(self) -> list[VM]:
        return list(self._vms.values())

    def get(self, name: str, create: bool = False) -> VM:
        with self._lock:
            if name not in self._vms:
                if not create:
                    raise UnknownVM(f"no VM named {name}")
                if not VM_NAME.fullmatch(name):
                    raise VMError("a VM name is made of a-z, 0-9 and '-'")
                self._vms[name] = VM(name, self.paths)
            return self._vms[name]

    def remove(self, name: str) -> None:
        vm = self.get(name)
        vm.stop()
        with self._lock:
            if self._vms.get(name) is vm:       # and not a new one
                del self._vms[name]

    def stop_all(self) -> None:
        errors = []
        for vm in self.list():
            try:
                vm.stop()
            except Exception as e:
                errors.append(e)
        if errors:
            raise ExceptionGroup("some VMs did not stop", errors)

    @contextlib.contextmanager
    def record(self, vm: str, agent: str, command: str, part: bool = False):
        """Log an operation as the CLI command that does the same thing. The parts of one command make one entry."""
        with self._lock:
            event = next((e for e in reversed(self._activity) if e["vm"] == vm), None)
            if not part or not event or (event["agent"], event["command"]) != (agent, command):
                event = {"id": next(self._ids), "time": time.time(), "vm": vm, "agent": agent,
                         "command": command, "state": "running", "ms": None, "detail": ""}
                self._activity.append(event)
                self.activity_revision += 1
            result = event.copy()
        start = time.monotonic()
        try:
            yield result
        except Exception as e:
            result |= {"state": "failed", "detail": str(e)[:300]}
            raise
        else:
            if result["state"] == "running":
                result["state"] = "done"
        finally:
            result["ms"] = round((time.monotonic() - start) * 1000)
            with self._lock:
                # Publish state, duration and detail together. A late successful part
                # must not hide an error already reported by a concurrent part.
                if event["state"] != "failed" or result["state"] == "failed":
                    event.update(result)
                    self.activity_revision += 1

    def activity(self, vm: str | None = None, *, limit: int | None = None) -> list[dict]:
        """A consistent copy of the most recent matching entries, oldest first."""
        with self._lock:
            recent = (dict(e) for e in reversed(self._activity) if vm is None or e["vm"] == vm)
            return list(itertools.islice(recent, limit))[::-1]
