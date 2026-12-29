"""The named VMs of this computer, and a record of who did what to them."""

from __future__ import annotations

import contextlib
import itertools
import re
import threading
import time
from collections import deque

from .paths import Paths
from .vm import VM, VMError

VM_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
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
        start = time.monotonic()
        try:
            yield event
        except Exception as e:
            event |= {"state": "failed", "detail": str(e)[:300]}
            raise
        else:
            if event["state"] == "running":
                event["state"] = "done"
        finally:
            event["ms"] = round((time.monotonic() - start) * 1000)

    def activity(self, vm: str | None = None) -> list[dict]:
        return [e for e in list(self._activity) if vm is None or e["vm"] == vm]
