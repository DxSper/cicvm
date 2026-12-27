"""One CIC virtual machine: start, shell, input, USB, snapshots, EEPROM."""

from __future__ import annotations

import contextlib
import json
import re
import shutil
import threading
import time
from pathlib import Path

from . import fat, storage
from .console import READY, SETTLED, Console
from .display import Display
from .engine import FRAME, LOG, Engine
from .guest import CommandTimeout, Gps, LostOutput, Shell, ShellError
from .knob import Knob
from .paths import Paths

BOOT_SILENCE = 300             # a start that logs nothing for this long is stuck
BOOT_ATTEMPTS = 3
SHELL_SILENCE = 90
SETTLE_TIMEOUT = 900
STICK_TIMEOUT = 240
READY_SNAPSHOT = "ready"
SNAPSHOT_NAME = re.compile(r"\w[\w.-]{0,63}")
EEPROM_SIZE = 0x2000
MONITOR_CHUNK = 1024            # bytes; the monitor cuts lines at 4095 characters
FLASH_HEADER = 0x1000
FLASH_ATTEMPTS = 10
_FAULT = r"(?:pass|fail|fail_next|nak|drop|trunc N|pause N|fail_addr N N)".replace("N", r"(?:0x[\da-fA-F]+|\d+)")
FAULTS = re.compile(rf"\s*(?:{_FAULT}(?:\s*(?:;|=>)\s*{_FAULT})*)?\s*")
IMAGE_SUFFIXES = {".img", ".ima", ".raw", ".bin"}


class VMError(RuntimeError):
    """A request the VM cannot satisfy in its present state."""


class Busy(VMError):
    pass


class Wedged(VMError):
    """The guest hung during its start-up.

    HmiMain has a race: a high-priority thread spins until another thread has finished
    an initialisation, and so keeps it from running. Only a restart helps.
    """


class VM:
    def __init__(self, name: str, paths: Paths):
        self.name = name
        self.paths = paths
        self.rundir = paths.home / "run" / name
        self.state = "off"              # off, starting, ready, failed
        self.error = ""
        self.task = ""                  # what holds the VM right now
        self.stick: dict | None = None
        self.loaded = ""                # snapshot held in the engine's memory
        self.warp = self.paused = False
        self.launches = 0
        self.console = Console(self.rundir / LOG)
        self.last_image: Path | None = None
        self._sticks = 0
        self._started = 0.0
        self._engine: Engine | None = None
        self._lock = threading.RLock()
        self._saved_knob = (0, 0)
        self._baseline: dict | None = None      # flash and EEPROM at the last snapshot

    # ---- state

    @contextlib.contextmanager
    def reserve(self, task: str, wait: float = 30):
        """One operation at a time; others queue for a while, then get Busy."""
        if not self._lock.acquire(timeout=wait):
            raise Busy(f"{self.name} is busy: {self.task}")
        previous, self.task = self.task, task
        try:
            yield
        finally:
            self.task = previous
            self._lock.release()

    @property
    def alive(self) -> bool:
        return self._engine is not None and self._engine.alive

    def _require(self) -> Engine:
        if self.state != "ready" or not self.alive:
            raise VMError(f"{self.name} is not running")
        if self.paused:
            self._engine.monitor("cont")
            self.paused = False
        return self._engine

    def status(self) -> dict:
        engine = self._engine
        if self.state == "ready" and engine and not engine.alive:
            self.state, self.error = "failed", engine.last_words() or "the engine stopped"
        status = {"name": self.name, "state": self.state, "error": self.error, "task": self.task,
                  "snapshot": self.loaded, "warp": self.warp, "paused": self.paused, "usb": self.stick}
        if engine and engine.alive:
            status |= engine.usage()
            status["uptime"] = round(time.monotonic() - self._started)
            status["log"] = self.console.size()
            if self.state == "starting":
                status["progress"] = self.console.progress()
        return status

    # ---- power

    def start(self, cold: bool = False) -> None:
        """Resume from the "ready" snapshot, or boot and take it."""
        with self.reserve("start"):
            if self.alive:
                raise VMError(f"{self.name} is already running")
            self._shutdown()
            self.paths.check()
            self.state, self.error = "starting", ""
            try:
                ready = self._snapshot_file(READY_SNAPSHOT)
                if cold or not ready.is_file():
                    self._boot()
                    self._baseline = self._storage()
                    self._write_snapshot(ready)
                    self._shutdown()
                self._launch()
                self._read_snapshot(ready)
            except Exception as e:
                self._shutdown()
                self.state, self.error = "failed", str(e)
                raise
            self.state = "ready"

    def _boot(self, flash: Path | None = None, eeprom: bytes = b"") -> None:
        """Boot with a steady clock: against real time, a slow computer misses the guest's deadlines."""
        for attempt in range(1, BOOT_ATTEMPTS + 1):
            self._launch(steady=True, flash=flash)
            self._set_eeprom(0, eeprom)
            try:
                self._await_ready()
                self._open_shell()
                if not self.knob.announce():
                    raise Wedged("the display did not accept the controller")
                self._settle()
                return
            except Wedged:
                if attempt == BOOT_ATTEMPTS or not self.alive:
                    raise
                self._shutdown()

    def _launch(self, steady: bool = False, flash: Path | None = None) -> None:
        shutil.rmtree(self.rundir, ignore_errors=True)
        self.rundir.mkdir(parents=True, exist_ok=True)
        self.knob = Knob()
        self._engine = Engine(self.paths, self.rundir, self.knob.in_port, self.knob.out_port, steady, flash)
        self.display = Display(self.rundir / FRAME)
        self._gps = Gps(self._engine.gps_port)
        self._shell: Shell | None = None
        self.launches += 1
        self._started, self._sticks = time.monotonic(), 0
        self.stick, self.loaded, self.warp, self.paused = None, "", False, False

    def _await_ready(self) -> None:
        engine = self._engine
        line, offset, size, since = None, 0, 0, time.monotonic()
        while line is None:
            line, offset = self.console.wait(READY.decode(), offset, 5, lambda: engine.alive)
            if not engine.alive:
                raise VMError(engine.last_words() or "the engine stopped")
            if self.console.size() != size:
                size, since = self.console.size(), time.monotonic()
            elif time.monotonic() - since > BOOT_SILENCE:
                raise Wedged(f"the start is stuck: no log for {BOOT_SILENCE} s")

    def _settle(self) -> None:
        """Wait for the last start-up job: it writes to the shell's terminal and can take its input."""
        deadline = time.monotonic() + SETTLE_TIMEOUT
        line, offset = None, 0
        while line is None and time.monotonic() < deadline:
            line, offset = self.console.wait(SETTLED.decode(), offset, 5, lambda: self.alive)
            try:
                self._shell.run("true", SHELL_SILENCE)
            except CommandTimeout as e:
                raise Wedged("the guest hung during its start-up") from e

    def _open_shell(self) -> None:
        if self._shell:
            self._shell.close()
        self._shell = Shell(self._engine.shell_port)
        size, since = 0, time.monotonic()
        while time.monotonic() - since < SHELL_SILENCE:
            try:
                if "QNX" in self._shell.run("uname -s", 5)[0]:
                    return
            except CommandTimeout:
                pass
            if self.console.size() != size:
                size, since = self.console.size(), time.monotonic()
        raise Wedged("the guest does not answer on its shell")

    def reboot(self) -> None:
        """Cut the power and boot again. The flash and the EEPROM keep their contents."""
        with self.reserve("reboot"):
            self._require()
            if self.stick:
                raise VMError("unplug the USB stick first")
            with contextlib.suppress(ShellError):
                self._shell.run("sync", 10)
            flash = self.paths.home / "run" / f"{self.name}.flash"
            state = flash.with_suffix(".snap")
            try:
                eeprom = self._copy_storage(flash)
                self._shutdown()
                self.state = "starting"
                self._boot(flash, eeprom)
                self._write_snapshot(state)
                self._shutdown()
                self._launch()
                self._read_snapshot(state)
                self.loaded = ""
            except Exception as e:
                self._shutdown()
                self.state, self.error = "failed", str(e)
                raise
            finally:
                flash.unlink(missing_ok=True)
                self._remove_snapshot(state)
            self.state = "ready"

    def _copy_storage(self, flash: Path) -> bytes:
        """Write the current flash to a file and return the EEPROM."""
        monitor = self._engine.monitor
        with open(self.paths.flash, "rb") as f:
            header = f.read(FLASH_HEADER)
        size = self.paths.flash.stat().st_size
        for _ in range(FLASH_ATTEMPTS):
            monitor("stop")
            monitor(f'pmemsave 0 {size} "{flash.as_posix()}"')
            with open(flash, "rb") as f:
                if f.read(FLASH_HEADER) == header:
                    return self.eeprom_read(0, EEPROM_SIZE)
            monitor("cont")     # The chip was writing: it answers with its status.
            time.sleep(0.2)
        raise VMError("the flash is busy")

    def stop(self) -> None:
        # Does not wait for the lock: stopping must work while something else hangs.
        self.state, self.error = "off", ""
        self._shutdown()

    def _shutdown(self) -> None:
        if self._engine is None:
            return
        self._engine.stop()
        self._gps.close()
        self.knob.close()
        if self._shell:
            self._shell.close()
        self._engine, self.stick, self.loaded = None, None, ""

    def pause(self) -> None:
        """Freeze the guest and its clock. The next operation resumes it."""
        with self.reserve("pause"):
            self._require().monitor("stop")
            self.paused = True

    def resume(self) -> None:
        self._require()

    # ---- shell and input

    def run(self, command: str, timeout: float = 60) -> tuple[str, int]:
        with self.reserve(f"run {command}"):
            self._require()
            return self._shell.run(command, timeout)

    def _sh(self, command: str, timeout: float = 60) -> str:
        output, status = self._shell.run(command, timeout)
        if status:
            raise ShellError(f"{command}: {output.strip() or f'status {status}'}")
        return output

    def turn(self, steps: int) -> None:
        self._require()
        self.knob.turn(steps)

    def press(self, key: str, hold: float = 0.1) -> None:
        self._require()
        self.knob.press(key, hold)

    # ---- snapshots

    def snapshots(self) -> dict[str, dict]:
        try:
            files = sorted(self.paths.snapshots().glob("*.snap"))
        except OSError:
            return {}
        return {f.stem: {"size": f.stat().st_size, "created": f.stat().st_mtime} for f in files}

    def _snapshot_file(self, name: str) -> Path:
        if not SNAPSHOT_NAME.fullmatch(name):
            raise VMError(f"not a valid snapshot name: {name}")
        return self.paths.snapshots() / f"{name}.snap"

    def save(self, name: str) -> None:
        """Keep the whole machine under `name`, usable by every VM."""
        with self.reserve(f"snapshot {name}"):
            self._require()
            if self.stick:
                raise VMError("unplug the USB stick first")
            self._baseline = self._storage()
            self._write_snapshot(self._snapshot_file(name))

    def _write_snapshot(self, target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(f"{target.stem}.{self.name}.tmp")
        monitor = self._engine.monitor
        self._shell.drain()
        monitor.checked("cic_snap save")
        self._saved_knob = self.knob.state
        monitor.checked(f"cic_snap write {partial.as_posix()}")
        target.with_suffix(".json").write_text(json.dumps({"knob": self._saved_knob, "storage": self._baseline}))
        partial.replace(target)
        self.loaded = target.stem

    def restore(self, name: str) -> None:
        with self.reserve(f"restore {name}"):
            self._require()
            if self.stick:
                raise VMError("unplug the USB stick first")
            if name == self.loaded:
                self._engine.monitor.checked("cic_snap load")
                self.knob.state = self._saved_knob
                self._shell.drain()
            else:
                self._read_snapshot(self._snapshot_file(name))

    def _read_snapshot(self, file: Path) -> None:
        if not file.is_file():
            raise VMError(f"no snapshot named {file.stem}")
        self._load_file(file)
        self._open_shell()
        self.loaded = file.stem

    def _load_file(self, file: Path) -> None:
        self._engine.monitor.checked(f"cic_snap read {file.as_posix()}")
        beside = json.loads(file.with_suffix(".json").read_text())
        self._saved_knob, self._baseline = tuple(beside["knob"]), beside.get("storage")
        self.knob.state = self._saved_knob

    def _storage(self) -> dict:
        try:
            listing, _ = self._shell.run(storage.LIST)
        except LostOutput:
            listing, _ = self._shell.run(storage.LIST)
        return {"files": storage.parse(listing),
                "eeprom": self._read_eeprom(0, EEPROM_SIZE).hex()}

    def changes(self) -> dict[str, list]:
        """Files of the flash and EEPROM ranges that differ from the last snapshot saved or loaded."""
        with self.reserve("changes"):
            self._require()
            if self._baseline is None:
                raise VMError("this snapshot was made by an older cicvm: save a new one first")
            now = self._storage()
            return storage.compare(self._baseline["files"], now["files"]) | {
                "eeprom": storage.ranges(bytes.fromhex(self._baseline["eeprom"]), bytes.fromhex(now["eeprom"]))}

    def delete_snapshot(self, name: str) -> None:
        file = self._snapshot_file(name)
        if not file.is_file():
            raise VMError(f"no snapshot named {name}")
        self._remove_snapshot(file)
        if self.loaded == name:
            self.loaded = ""

    @staticmethod
    def _remove_snapshot(file: Path) -> None:
        file.unlink(missing_ok=True)
        file.with_suffix(".json").unlink(missing_ok=True)

    # ---- USB

    def plug(self, source: Path, usb0: bool = False) -> str:
        """Plug a disk image, or a folder turned into one. Return the mount point."""
        with self.reserve(f"plug {Path(source).name}"):
            engine = self._require()
            if self.stick:
                raise VMError("a USB stick is already plugged in")
            source = Path(source).resolve()
            image = source
            if source.is_dir():
                image = self.rundir / "stick.img"
                fat.build(source, image)
            elif source.suffix.lower() not in IMAGE_SUFFIXES or not source.is_file():
                raise VMError(f"neither a folder nor a disk image: {source}")
            self._sticks += 1
            drive, device = f"drive{self._sticks}", f"stick{self._sticks}"
            before = self._mounts()
            engine.monitor(f"drive_add 0 if=none,id={drive},file={image.as_posix()},format=raw")
            engine.monitor(f"device_add usb-storage,id={device},drive={drive}")
            deadline = time.monotonic() + STICK_TIMEOUT
            while not (new := self._mounts() - before):
                if time.monotonic() > deadline:
                    engine.monitor(f"device_del {device}")
                    engine.monitor(f"drive_del {drive}")
                    raise VMError("the CIC did not mount the USB stick")
                time.sleep(0.5)
            self.stick = {"source": str(source), "image": str(image), "mount": new.pop()}
            if usb0:
                self._sh(f"rm -f /fs/usb0; ln -sP {self.stick['mount']} /fs/usb0")
            return self.stick["mount"]

    def _mounts(self) -> set[str]:
        return set(re.findall(r" on (/mnt/umass\w+)", self._shell.run("mount")[0]))

    def unplug(self) -> None:
        """Unmount and remove the stick. Its image keeps what the CIC wrote."""
        with self.reserve("unplug"):
            engine = self._require()
            if not self.stick:
                raise VMError("no USB stick is plugged in")
            self._shell.run(f"cd /; sync; umount {self.stick['mount']}")
            engine.monitor(f"device_del stick{self._sticks}")
            time.sleep(1.5)     # the guest has to notice before the drive goes away
            engine.monitor(f"drive_del drive{self._sticks}")
            self.last_image = Path(self.stick["image"])
            self.stick = None

    def stick_image(self) -> fat.Image:
        if self.stick:
            raise VMError("unplug the USB stick before reading it")
        if self.last_image is None or not self.last_image.is_file():
            raise VMError("no USB stick has been plugged in")
        return fat.Image(self.last_image)

    # ---- EEPROM and engine

    def eeprom_read(self, address: int, length: int) -> bytes:
        self._check_range(address, length)
        self._require()
        return self._read_eeprom(address, length)

    def _read_eeprom(self, address: int, length: int) -> bytes:
        reply = self._engine.monitor.checked(f"cic_e2p get {address:#x} {length}")
        return bytes.fromhex(reply.rsplit(" ", 1)[1])

    def eeprom_write(self, address: int, data: bytes) -> None:
        """Set the emulated chip directly, without the guest."""
        self._check_range(address, len(data))
        self._require()
        self._set_eeprom(address, data)

    def _set_eeprom(self, address: int, data: bytes) -> None:
        for i in range(0, len(data), MONITOR_CHUNK):
            self._engine.monitor.checked(f"cic_e2p set {address + i:#x} {data[i:i + MONITOR_CHUNK].hex()}")

    @staticmethod
    def _check_range(address: int, length: int) -> None:
        if not (0 <= address and 0 < length and address + length <= EEPROM_SIZE):
            raise VMError(f"outside the {EEPROM_SIZE}-byte EEPROM")

    def eeprom_faults(self, directives: str) -> None:
        """Arm faults for the guest's next writes and restart the trace. Empty: none."""
        if not FAULTS.fullmatch(directives):
            raise VMError(f"not a valid fault: {directives}")
        self._require().monitor.checked(f"cic_e2p arm {directives}".strip())

    def eeprom_trace(self) -> list[str]:
        return self._require().monitor.checked("cic_e2p trace").splitlines()[:-1]

    def set_warp(self, on: bool) -> None:
        """Skip the virtual time the guest spends idle."""
        self._require().monitor.checked(f"cic_warp {'on' if on else 'off'}")
        self.warp = on

    def counters(self) -> dict[str, int]:
        reply = self._require().monitor("cic_stats")
        return {key: int(value) for key, value in re.findall(r"(\w+)=(\d+)", reply)}

