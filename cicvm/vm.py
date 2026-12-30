"""One CIC virtual machine: start, shell, input, USB, snapshots, EEPROM."""

from __future__ import annotations

import contextlib
import os
import re
import shlex
import shutil
import stat
import struct
import tarfile
import tempfile
import threading
import time
from pathlib import Path, PurePosixPath

from . import disk, fat, snapshot, storage, transfer
from .car import Car
from .console import READY, SETTLED, Console
from .display import Display
from .engine import DISK_ADDRESS, FRAME, LOG, Engine
from .guest import CommandTimeout, Gps, LostOutput, Shell, ShellError
from .limits import FAULT_BYTES, FAULTS, READY_SNAPSHOT, RESERVED, valid_snapshot
from .locks import SharedLock
from .loopback import LOOPBACK, free_ports
from .paths import Paths
from .phone import ANDROID_AUTO, Phone
from .storage import EEPROM_SIZE
from .video import Video, Viewer

BOOT_SILENCE = 300             # a start that logs nothing for this long is stuck
BOOT_ATTEMPTS = 3
SHELL_SILENCE = 90
HMI_TIMEOUT = 120
SETTLE_TIMEOUT = 900
GUEST_IP = "10.0.2.15"
ADAPTER_DRIVER = "/lib/dll/devn-asix.so"
ADAPTER_TIMEOUT = 20
SERVER_TIMEOUT = 20
FTP, TELNET = 21, 23
STICK_TIMEOUT = 240
MOUNTS, DISKS = "/mnt/umass*", "/dev/umass/*"
COPY_TIMEOUT = 900
COPY_ROOM = 16 << 20           # bytes; the end of an archive, and what `du` does not count
FIRST_BOOT = threading.Lock()   # one VM creates the initial snapshot, the others resume it
SNAPSHOT_FILES = SharedLock()   # a snapshot is two files, shared by every VM
FLASH_HEADER = 0x1000
FLASH_ATTEMPTS = 10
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


def unfit_for_windows(names: list[str]) -> str:
    """The first name Windows refuses, turns into a hidden stream, or confuses with another."""
    seen = set()
    for name in names:
        if set(name) & set('<>:"|?*\\') or name.lower() in seen or any(
                part.endswith((" ", ".")) or RESERVED.fullmatch(part) for part in PurePosixPath(name).parts):
            return name
        seen.add(name.lower())
    return ""


class VM:
    def __init__(self, name: str, paths: Paths):
        self.name = name
        self.paths = paths
        self.rundir = paths.home / "run" / name
        self.state = "off"              # off, starting, ready, failed
        self.error = ""
        self.task = ""                  # what holds the VM right now
        self.stick: dict | None = None
        self.network: dict | None = None
        self.phone: Phone | None = None
        self.video: Video | None = None
        self.loaded = ""                # snapshot held in the engine's memory
        self._loaded_file: tuple | None = None     # another VM may replace either file
        self.warp = self.paused = False
        self.run_id = ""
        self.console = Console(self.rundir / LOG)
        self.last_image: Path | None = None
        self._stick = ""                # its name in the engine
        self._sticks = 0
        self._started = 0.0
        self._engine: Engine | None = None
        self._gps: Gps | None = None
        self._shell: Shell | None = None
        self._lock = threading.RLock()
        self._pausing = threading.Lock()
        self._power = threading.RLock()     # held while an engine starts or the VM is stopped for good
        self._stopped = False
        self._saved_car: list = []
        self._baseline: dict | None = None      # files and EEPROM at the last snapshot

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
        engine = self._engine           # another thread may clear it
        return engine is not None and engine.alive

    def _require(self, run_id: str | None = None) -> Engine:
        if run_id is not None and run_id != self.run_id:
            raise VMError("this VM has restarted. Try the operation again")
        if self.state != "ready" or not self.alive:
            raise VMError(f"{self.name} is not running")
        with self._pausing:
            if self.paused:
                self._engine.monitor("cont")
                self.paused = self.car.quiet = False
        return self._engine

    def _require_nothing_plugged(self) -> None:
        if self.stick:
            raise VMError("unplug the USB stick first")
        if self.network:
            raise VMError("unplug the network adapter first: cicvm net unplug")
        if self.phone:
            raise VMError("unplug the phone first: cicvm phone unplug")

    def status(self) -> dict:
        engine, phone, video = self._engine, self.phone, self.video
        if self.state == "ready" and engine and not engine.alive:
            self.state, self.error = "failed", engine.last_words() or "the engine stopped"
        status = {"name": self.name, "state": self.state, "error": self.error, "task": self.task, "run_id": self.run_id,
                  "snapshot": self.loaded, "warp": self.warp, "paused": self.paused, "usb": self.stick,
                  "network": self.network, "phone": phone.status() if phone else None,
                  "video": video.status() if video else None}
        if engine and engine.alive:
            status |= engine.usage()
            status["uptime"] = round(time.monotonic() - self._started)
            status["log"] = self.console.size()
            if self.state == "ready":
                status["trip"] = self.car.trip._asdict()
            if self.state == "starting":
                status["progress"] = self.console.progress()
        return status

    # ---- power

    def start(self, cold: bool = False, *, snapshot: str | None = None) -> None:
        """Resume a named snapshot directly, or use the shared initial boot."""
        if cold and snapshot is not None:
            raise VMError("cannot boot cold and start from a snapshot")
        with self.reserve("start"):
            if self.alive:
                raise VMError(f"{self.name} is already running")
            self._shutdown()
            self.paths.check()
            self.state, self.error = "starting", ""
            try:
                source = self._snapshot_file(READY_SNAPSHOT if snapshot is None else snapshot)
                if snapshot is not None:
                    if not source.is_file():
                        raise VMError(f"no snapshot named {snapshot}")
                elif cold or not source.is_file():
                    with FIRST_BOOT:
                        if self._stopped:
                            raise VMError(f"{self.name} was stopped")
                        if cold or not source.is_file():
                            self._create_ready(source)
                self._launch()
                self._read_snapshot(source)
            except Exception as e:
                self._shutdown()
                self.state, self.error = "failed", str(e)
                raise
            self.state = "ready"

    def _create_ready(self, ready: Path) -> None:
        with self._kept("disk") as blank:
            disk.write(blank)
            self._boot(disk_image=blank)
            self._baseline = self._storage()
            self._write_snapshot(ready)

    @contextlib.contextmanager
    def _kept(self, kind: str):
        """A file for one start, outside the run directory, which each launch empties."""
        file = self.paths.home / "run" / f"{self.name}.{kind}"
        file.parent.mkdir(parents=True, exist_ok=True)
        try:
            yield file
        finally:
            self._shutdown()        # the engine holds the file open
            file.unlink(missing_ok=True)

    def _boot(self, disk_image: Path, flash: Path | None = None, eeprom: bytes = b"") -> None:
        """Boot with a steady clock: against real time, a slow computer misses the guest's deadlines."""
        for attempt in range(1, BOOT_ATTEMPTS + 1):
            self._launch(True, flash, disk_image)
            self._set_eeprom(0, eeprom)
            try:
                self._await_ready()
                self._open_shell()
                if not self.car.wait_for_hmi(HMI_TIMEOUT):
                    raise Wedged("the display did not accept the controller")
                self._settle()
                self._shell.nest(SHELL_SILENCE)
                return
            except Wedged:
                if attempt == BOOT_ATTEMPTS or not self.alive:
                    raise
                self._shutdown()

    def _launch(self, boot: bool = False, flash: Path | None = None, disk_image: Path | None = None) -> None:
        with self._power:
            if self._stopped:
                raise VMError(f"{self.name} was stopped")
            shutil.rmtree(self.rundir, ignore_errors=True)
            self.rundir.mkdir(parents=True, exist_ok=True)
            self._gps = self._shell = None
            display = Display(self.rundir / FRAME)
            run_id = os.urandom(8).hex()
            self.car = Car()
            try:
                engine = Engine(self.paths, self.rundir, self.car.in_port, self.car.out_port,
                                boot, flash, disk_image)
            except Exception:
                self.car.close()
                raise
            # Readers can ask for a frame as soon as the engine becomes visible.
            self.display = display
            self.run_id = run_id
            self._started, self._sticks, self._adapters, self._phones = time.monotonic(), 0, 0, 0
            self.stick, self.network, self.loaded, self.warp, self.paused = None, None, "", False, False
            self._engine = engine
            self._gps = Gps(engine.gps_port)
            self.video = Video(engine.video_port)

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
        if line is None:
            raise Wedged(f"the start did not end in {SETTLE_TIMEOUT} s")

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
        """Cut the power and boot again. The flash, the disk and the EEPROM keep their contents."""
        with self.reserve("reboot"):
            self._require()
            self._require_nothing_plugged()
            with contextlib.suppress(ShellError):
                self._shell.run("sync", 10)
            state, trip = self.paths.home / "run" / f"{self.name}.snap", self.drive()
            try:
                with self._kept("flash") as flash, self._kept("disk") as disk_image:
                    eeprom = self._copy_storage(flash, disk_image)
                    self._shutdown()
                    self.state = "starting"
                    self._boot(disk_image, flash, eeprom)
                    self._write_snapshot(state)
                self._launch()
                self._read_snapshot(state)
                self.loaded = ""
                self.car.drive(**trip)
            except Exception as e:
                self._shutdown()
                self.state, self.error = "failed", str(e)
                raise
            finally:
                with contextlib.suppress(OSError):
                    self._remove_snapshot(state)
            self.state = "ready"

    def _copy_storage(self, flash: Path, disk_image: Path) -> bytes:
        """Write the current flash and disk to files and return the EEPROM."""
        monitor = self._engine.monitor
        with open(self.paths.flash, "rb") as f:
            header = f.read(FLASH_HEADER)
        size = self.paths.flash.stat().st_size
        for _ in range(FLASH_ATTEMPTS):
            monitor("stop")
            self._attach(f'pmemsave 0 {size} "{flash.as_posix()}"')
            with open(flash, "rb") as f:
                if f.read(FLASH_HEADER) == header:
                    self._attach(f'pmemsave {DISK_ADDRESS:#x} {disk.SIZE_MB << 20} "{disk_image.as_posix()}"')
                    if (flash.stat().st_size, disk_image.stat().st_size) != (size, disk.SIZE_MB << 20):
                        raise VMError("no room to copy the flash and the disk")
                    return self.eeprom_read(0, EEPROM_SIZE)
            monitor("cont")     # The chip was writing: it answers with its status.
            time.sleep(0.2)
        raise VMError("the flash is busy")

    def stop(self) -> None:
        """For good: the fleet makes a new VM for the next start."""
        # Does not wait for the operation in progress: stopping must work while it hangs.
        with self._power:
            self._stopped = True
            self.state, self.error = "off", ""
            self._shutdown()

    def _shutdown(self) -> None:
        with self._power:
            if self._engine is None:
                return
            self._engine.stop()
            self.car.close()
            for part in (self._gps, self.video, self._shell, self.phone):
                if part:
                    part.close()
            self._engine = self.stick = self.network = self.phone = self.video = None
            self.loaded = ""

    def pause(self) -> None:
        """Freeze the guest and its clock. The next operation resumes it."""
        with self.reserve("pause"):
            engine = self._require()
            with self._pausing:
                engine.monitor("stop")
                self.paused = self.car.quiet = True

    def resume(self) -> None:
        self._require()

    # ---- shell and input

    def run(self, command: str, timeout: float = 60, *, run_id: str | None = None) -> tuple[str, int]:
        with self.reserve(f"run {command}"):
            self._require(run_id)
            return self._shell.run(command, timeout)

    def _sh(self, command: str, timeout: float = 60) -> str:
        output, status = self._shell.run(command, timeout)
        if status:
            raise ShellError(f"{command}: {output.strip() or f'status {status}'}")
        return output

    def _controls(self, run_id: str | None) -> Car:
        """Bind an input to one running car, even if the VM name is reused."""
        with self._power:
            self._require(run_id)
            return self.car

    def turn(self, steps: int, *, run_id: str | None = None) -> None:
        self._controls(run_id).turn(steps)

    def press(self, key: str, hold: float = 0.1, *, run_id: str | None = None) -> None:
        self._controls(run_id).press(key, hold)

    def volume(self, steps: int, *, run_id: str | None = None) -> None:
        self._controls(run_id).volume(steps)

    def drive(self, *, run_id: str | None = None, **values: float) -> dict[str, float]:
        """Change what the car tells about its trip. Returns all of it."""
        if not values:
            if self.state != "ready" or not self.alive:
                raise VMError(f"{self.name} is not running")
            return self.car.trip._asdict()
        return self._controls(run_id).drive(**values)._asdict()

    def most(self, block: int, instance: int, function: int, data: bytes) -> None:
        """Send a MOST message as a control of the car would."""
        self._require()
        self.car.message(block, instance, function, data)

    def traffic(self, start: int | None = None) -> tuple[list, int]:
        """What the CIC and the car have told each other. A paused VM stays paused."""
        if not self.alive:
            raise VMError(f"{self.name} is not running")
        return self.car.traffic(start)

    # ---- snapshots

    def snapshots(self) -> dict[str, dict]:
        self.paths.check()
        folder = self.paths.snapshots()
        found = {}
        try:
            files = sorted(folder.iterdir())
        except FileNotFoundError:
            return found
        for file in files:
            if not file.match("*.snap"):
                continue
            with contextlib.suppress(FileNotFoundError):        # another VM may delete it
                about = file.stat()
                if stat.S_ISREG(about.st_mode):
                    found[file.stem] = {"size": about.st_size, "created": about.st_mtime}
        return found

    def _snapshot_file(self, name: str) -> Path:
        if not valid_snapshot(name):
            raise VMError(f"not a valid snapshot name: {name}")
        return self.paths.snapshots() / f"{name}.snap"

    def save(self, name: str) -> None:
        """Keep the whole machine under `name`, usable by every VM."""
        with self.reserve(f"snapshot {name}"):
            self._require()
            self._require_nothing_plugged()
            if name.lower() == READY_SNAPSHOT:      # one file for Windows
                raise VMError(f"{name} is the state every VM starts from: choose another name")
            target = self._snapshot_file(name)
            previous, self._baseline = self._baseline, self._storage()
            try:
                self._write_snapshot(target)
            except Exception:
                self._baseline = previous
                raise

    def _write_snapshot(self, target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(f"{target.stem}.{self.name}.tmp")
        self.loaded = ""        # what the engine holds in memory changes now
        monitor = self._engine.monitor
        self._shell.drain()
        monitor.checked("cic_snap save")
        self._saved_car = self.car.state
        beside = partial.with_suffix(".json.tmp")
        try:
            monitor.checked(f"cic_snap write {partial.as_posix()}")
            snapshot.write(partial, beside, self._saved_car, self._baseline)
            self._loaded_file = self._publish_snapshot(partial, beside, target)
        finally:
            for file in (partial, beside):
                with contextlib.suppress(OSError):
                    file.unlink(missing_ok=True)
        self.loaded = target.stem

    @staticmethod
    def _publish_snapshot(partial: Path, beside: Path, target: Path) -> tuple | None:
        """Replace the large file last. Only the small metadata file needs a backup."""
        metadata = target.with_suffix(".json")
        backup = metadata.with_suffix(".json.bak")
        with SNAPSHOT_FILES:
            if backup.is_file() and target.is_file():
                # Do not overwrite the only valid metadata left by an interrupted save.
                _, recovered = VM._metadata(target)
                if recovered:
                    backup.replace(metadata)
            previous = metadata.exists()
            if previous:
                metadata.replace(backup)
            try:
                beside.replace(metadata)
                partial.replace(target)
            except OSError:
                if previous:
                    backup.replace(metadata)
                else:
                    metadata.unlink(missing_ok=True)
                raise
            if previous:
                with contextlib.suppress(OSError):
                    backup.unlink()
            return snapshot.identity(target)

    def restore(self, name: str) -> None:
        with self.reserve(f"restore {name}"):
            self._require()
            self._require_nothing_plugged()
            file = self._snapshot_file(name)
            with SNAPSHOT_FILES.shared():
                if name == self.loaded and self._loaded_file and snapshot.identity(file) == self._loaded_file:
                    self._engine.monitor.checked("cic_snap load")
                    self.car.state = self._saved_car
                    self.video.cut()
                    self._shell.drain()
                    return
            self._read_snapshot(file)

    def _read_snapshot(self, file: Path) -> None:
        self._load_file(file)
        try:
            self._open_shell()
        except Exception as e:
            self.state, self.error = "failed", str(e)
            self._shutdown()
            raise
        self.loaded = file.stem

    @staticmethod
    def _metadata(file: Path) -> tuple[dict, bool]:
        if not file.is_file():
            raise VMError(f"no snapshot named {file.stem}")
        try:
            return snapshot.read(file)
        except (OSError, ValueError, KeyError, TypeError, OverflowError, struct.error) as e:
            raise VMError(f"the snapshot {file.stem} is damaged: {e}") from e

    def verify_snapshot(self, name: str) -> dict:
        """Check a snapshot without starting, pausing or restoring a VM."""
        file = self._snapshot_file(name)
        with SNAPSHOT_FILES.shared():
            state, backup = self._metadata(file)
            return {"name": name, "size": file.stat().st_size, "sha256": state.get("sha256"), "backup": backup}

    def _load_file(self, file: Path) -> None:
        with SNAPSHOT_FILES.shared():
            beside, backup = self._metadata(file)
            self.loaded = ""
            self._engine.monitor.checked(f"cic_snap read {file.as_posix()}")
            self._loaded_file = None if backup else snapshot.identity(file)
        self._saved_car, self._baseline = beside["car"], beside.get("storage")
        self.car.state = self._saved_car
        self.video.cut()

    def _storage(self) -> dict:
        try:
            listing = self._sh(storage.LIST)
        except LostOutput:
            listing = self._sh(storage.LIST)
        return {"files": storage.parse(listing),
                "eeprom": self._read_eeprom(0, EEPROM_SIZE).hex()}

    def changes(self) -> dict[str, list]:
        """Files of the flash and disk, and EEPROM ranges, that differ from the last snapshot saved or loaded."""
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
        with SNAPSHOT_FILES:
            file.unlink(missing_ok=True)
            file.with_suffix(".json").unlink(missing_ok=True)
            file.with_suffix(".json.bak").unlink(missing_ok=True)

    # ---- USB

    def plug(self, source: Path, usb0: bool = False) -> str:
        """Plug a disk image, or a folder turned into one. Return the mount point."""
        with self.reserve(f"plug {Path(source).name}"):
            self._require()
            if self.stick:
                raise VMError("a USB stick is already plugged in")
            source = Path(source).resolve()
            image = source
            if source.is_dir():
                image = self.rundir / "stick.img"
                if image == self.last_image:
                    # Keep the last stick readable if the new one cannot be mounted.
                    image = self.rundir / "stick2.img"
                fat.build(source, image)
            elif source.suffix.lower() not in IMAGE_SUFFIXES or not source.is_file():
                raise VMError(f"neither a folder nor a disk image: {source}")
            before = self._paths(MOUNTS)
            stick = self._insert(image)
            mount = ""
            try:
                mount = self._new_path(MOUNTS, before, "the CIC did not mount the USB stick")
                if usb0:
                    # Older releases could leave their link behind. Keep any unrelated file or link.
                    self._guest('if test -L /fs/usb0 && ! test -e /fs/usb0; then '
                                'case "$(ls -ld /fs/usb0)" in *" -> /mnt/umass"[0-9]*) rm -f /fs/usb0;; esac; fi; '
                                'if test -e /fs/usb0 || test -L /fs/usb0; then echo "/fs/usb0 is in use"; false; '
                                f'else ln -sP {shlex.quote(mount)} /fs/usb0; fi')
            except Exception:
                if mount:
                    with contextlib.suppress(ShellError, OSError):
                        self._sh(f"umount {shlex.quote(mount)}")
                self._eject(stick)
                raise
            self._stick = stick
            self.stick = {"source": str(source), "image": str(image), "mount": mount, "usb0": usb0}
            return mount

    def _insert(self, image: Path) -> str:
        self._sticks += 1
        stick = f"stick{self._sticks}"
        self._engine.monitor.add_drive(f"{stick}-image", image)
        try:
            self._attach(f"device_add usb-storage,id={stick},drive={stick}-image")
        except Exception:
            self._engine.monitor(f"drive_del {stick}-image")
            raise
        return stick

    def _eject(self, stick: str, devices: set[str] | None = None) -> None:
        # QEMU deletes the drive with the device. Wait for QNX to notice before reusing a USB port.
        self._attach(f"device_del {stick}")
        deadline = time.monotonic() + 1.5
        with contextlib.suppress(ShellError, OSError):
            while devices and time.monotonic() < deadline and devices <= self._paths(DISKS):
                time.sleep(0.05)

    def _paths(self, pattern: str) -> set[str]:
        return set(self._shell.run(f"echo {pattern}")[0].split()) - {pattern}

    def _new_path(self, pattern: str, before: set[str], problem: str) -> str:
        deadline = time.monotonic() + STICK_TIMEOUT
        while not (new := self._paths(pattern) - before):
            if time.monotonic() > deadline:
                raise VMError(problem)
            time.sleep(0.2)
        return min(new, key=len)

    def unplug(self) -> None:
        """Unmount and remove the stick. Its image keeps what the CIC wrote."""
        with self.reserve("unplug"):
            self._require()
            if not self.stick:
                raise VMError("no USB stick is plugged in")
            devices = self._paths(DISKS)
            mount = shlex.quote(self.stick["mount"])
            self._sh(f"cd /; sync; umount {mount}")
            try:
                if self.stick["usb0"]:
                    self._sh('if test -L /fs/usb0; then case "$(ls -ld /fs/usb0)" in '
                             f'*" -> "{mount}) rm -f /fs/usb0;; esac; fi')
            finally:
                self._eject(self._stick, devices)
                self.last_image = Path(self.stick["image"])
                self.stick = None

    # ---- copies

    def push(self, source: Path, target: str) -> None:
        """Copy a file or a folder of this computer into the CIC, as `cp -R` does."""
        source = Path(source).resolve()
        if not source.exists():
            raise VMError(f"no such file or folder: {source}")
        path = self._guest_path(target)
        with self.reserve(f"push {source.name}"), self._archive() as archive:
            self._require()
            name, quoted = source.name, shlex.quote(target)
            if self._shell.run(f"test -d {quoted}")[1]:
                path, name = path.parent, path.name
                if target.endswith("/") or source.is_dir() and not self._shell.run(f"test -e {quoted}")[1]:
                    raise VMError(f"not a folder: {target}")

            def as_root(member: tarfile.TarInfo) -> tarfile.TarInfo:
                member.uid = member.gid = 0
                if os.name == "nt":         # Windows does not know which files are programs
                    member.mode = 0o777
                return member

            with tarfile.open(archive, "w", format=tarfile.GNU_FORMAT, dereference=True) as tar:
                tar.add(source, name, filter=as_root)
            with transfer.stage(self._shell, archive) as staged:
                if staged:
                    self._guest(f"tar -xm -b 1 -f {staged} -C {shlex.quote(str(path))} && sync", COPY_TIMEOUT)
                else:
                    self._tar("-xm", archive, path)

    def pull(self, source: str, target: Path) -> Path:
        """Copy a file or a folder of the CIC to this computer. Return where it is."""
        path, target = self._guest_path(source), Path(target).resolve()
        if target.is_dir():
            target /= path.name
        if not target.parent.is_dir():
            raise VMError(f"no such folder: {target.parent}")
        with self.reserve(f"pull {path.name}"), self._archive() as archive:
            self._require()
            size, folder = self._copy_size(source)
            if folder or size > transfer.RECEIVE_LIMIT or not transfer.receive(self._shell, archive, path):
                with archive.open("wb") as stream:
                    disk.size_image(stream, size * 2 + COPY_ROOM)
                self._tar("-ch", archive, path.parent, path.name)
            copied = archive.parent / "files" / path.name
            with tarfile.open(archive) as tar:
                if os.name == "nt" and (name := unfit_for_windows(tar.getnames())):
                    raise VMError(f"Windows cannot hold a file of this name here: {name}")
                tar.extractall(copied.parent, filter="data")
            if copied.is_dir():
                shutil.copytree(copied, target, dirs_exist_ok=True)
            else:
                shutil.copy2(copied, target)
        return target

    def _copy_size(self, path: str) -> tuple[int, bool]:
        """Size in bytes and whether the source is a folder. Follow links, like tar -h."""
        path = shlex.quote(path)
        if self._shell.run(f"test -e {path}")[1]:
            raise VMError(f"no such file or folder on the CIC: {path}")
        if self._shell.run(f"test -d {path}")[1]:
            return int(self._guest(f"(set -- $(ls -lL {path}); echo $5)")), False
        return int(self._guest(f"du -sk {path}/.").split()[0]) << 10, True

    @contextlib.contextmanager
    def _archive(self):
        self.rundir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.rundir, prefix="copy-") as folder:
            yield Path(folder, "copy.tar")

    def _tar(self, options: str, archive: Path, folder: PurePosixPath, name: str = "") -> None:
        """Run the CIC's tar on a USB disk that holds an archive instead of a file system."""
        before = self._paths(DISKS)
        stick = self._insert(archive)
        disk = ""
        try:
            disk = self._new_path(DISKS, before, "the CIC did not find the USB disk")
            member = f" -- {shlex.quote(name)}" if name else ""
            self._guest(f"tar {options} -b 256 -f {disk} -C {shlex.quote(str(folder))}{member}"
                        " && sync", COPY_TIMEOUT)
        finally:
            self._eject(stick, {disk} if disk else None)

    def _guest(self, command: str, timeout: float = 60) -> str:
        output, status = self._shell.run(command, timeout)
        if status:
            raise VMError(output.strip() or f"{command}: status {status}")
        return output

    @staticmethod
    def _guest_path(text: str) -> PurePosixPath:
        path = PurePosixPath(text)
        if re.match(r"[A-Za-z]:", text):
            raise VMError(f"not a path of the CIC: {text} (in Git Bash, start it with //)")
        if path.name in ("", ".."):
            raise VMError(f"name a file or a folder of the CIC, not {text!r}")
        return path

    # ---- network

    def connect(self, ports: list[tuple[int, int]] = ()) -> dict:
        """Plug a USB Ethernet adapter on a private network. `ports`: (port of this computer or 0, port of the CIC)."""
        with self.reserve("net plug"):
            self._require()
            if self.network:
                raise VMError("the network adapter is already plugged in")
            self._adapters += 1
            before = self._interfaces()
            try:
                self._attach(f"netdev_add user,id=net{self._adapters},restrict=on,ipv6=off")
                for host, guest in ports:
                    self._attach(f"hostfwd_add net{self._adapters} tcp:127.0.0.1:{host}-{GUEST_IP}:{guest}")
                self._attach(f"device_add usb-asix,id=nic{self._adapters},netdev=net{self._adapters}")
                deadline = time.monotonic() + ADAPTER_TIMEOUT
                # The driver refuses to start until the USB stack has seen the adapter.
                while self._shell.run(f"mount -Tio-net {ADAPTER_DRIVER}")[1]:
                    self._wait_for_adapter(deadline)
                while not (new := self._interfaces() - before):
                    self._wait_for_adapter(deadline)
                interface = new.pop()
                self._sh(f"ifconfig {interface} {GUEST_IP} netmask 255.255.255.0 up")
                self._start_servers({guest for _, guest in ports})
                forwards = re.findall(rf"HOST_FORWARD\]\s+\S+\s+127\.0\.0\.1\s+(\d+)\s+{re.escape(GUEST_IP)}\s+(\d+)",
                                      self._engine.monitor("info usernet"))
            except Exception:
                self._detach_network()
                raise
            self.network = {"interface": interface, "address": GUEST_IP,
                            "ports": {int(guest): int(host) for host, guest in sorted(forwards)}}
            return self.network

    @staticmethod
    def _wait_for_adapter(deadline: float) -> None:
        if time.monotonic() > deadline:
            raise VMError("the CIC did not recognize the network adapter")
        time.sleep(0.5)

    def _start_servers(self, ports: set[int]) -> None:
        """The CIC has an FTP and a Telnet server, but does not start them."""
        if ports & {FTP, TELNET}:
            running = self._sh("pidin ar")
            if TELNET in ports and "devc-pty" not in running:
                self._sh("devc-pty -n 8")
            if "inetd" not in running:
                self._sh("inetd")
            deadline = time.monotonic() + SERVER_TIMEOUT
            while not ports & {FTP, TELNET} <= self._listening():
                if time.monotonic() > deadline:
                    raise VMError("the CIC's FTP and Telnet servers did not start")
                time.sleep(0.2)

    def _listening(self) -> set[int]:
        return {int(port) for port in re.findall(r"\*\.(\d+)\s.*LISTEN", self._sh("netstat -an"))}

    def watch_video(self) -> Viewer:
        video = self.video
        if self.state != "ready" or not video:
            raise VMError(f"{self.name} is not running")
        return video.watch()

    def disconnect(self) -> None:
        with self.reserve("net unplug"):
            self._require()
            if not self.network:
                raise VMError("no network adapter is plugged in")
            self._detach_network()
            self.network = None

    def _attach(self, command: str) -> None:
        """For the QEMU commands that only talk when they fail."""
        if reply := self._engine.monitor(command):
            raise VMError(reply.splitlines()[-1])

    def _interfaces(self) -> set[str]:
        return set(re.findall(r"^(en\d+):", self._sh("ifconfig -a"), re.M))

    def _detach_network(self) -> None:
        self._engine.monitor(f"device_del nic{self._adapters}")
        time.sleep(1.5)         # the guest has to notice before the network goes away
        self._engine.monitor(f"netdev_del net{self._adapters}")

    # ---- phone

    def plug_phone(self, target: tuple[str, int] = ANDROID_AUTO) -> dict:
        """Plug an Android phone with the accessory mode. A TCP server plays its application."""
        with self.reserve("phone plug"):
            self._require()
            if self.phone:
                raise VMError("a phone is already plugged in")
            self._phones += 1
            local, = free_ports(1)
            self._attach(f"chardev-add socket,id=app{self._phones},host={LOOPBACK},port={local},server=on,wait=off")
            try:
                self._attach(f"device_add usb-android,id=phone{self._phones},chardev=app{self._phones}")
            except VMError:
                self._engine.monitor(f"chardev-remove app{self._phones}")
                raise
            self.phone = Phone(local, target)
            return self.phone.status()

    def unplug_phone(self) -> None:
        with self.reserve("phone unplug"):
            self._require()
            if not self.phone:
                raise VMError("no phone is plugged in")
            self.phone.close()
            self._engine.monitor(f"device_del phone{self._phones}")
            self._engine.monitor(f"chardev-remove app{self._phones}")
            self.phone = None

    def stick_image(self) -> fat.Image:
        if self.stick:
            raise VMError("unplug the USB stick before reading it")
        if self.last_image is None or not self.last_image.is_file():
            raise VMError("no USB stick has been plugged in")
        return fat.Image(self.last_image)

    # ---- EEPROM and engine

    def eeprom_read(self, address: int, length: int) -> bytes:
        self._check_range(address, length)
        with self.reserve("read EEPROM"):
            self._require()
            return self._read_eeprom(address, length)

    def _read_eeprom(self, address: int, length: int) -> bytes:
        reply = self._engine.monitor.checked(f"cic_e2p get {address:#x} {length}")
        data = bytes.fromhex(reply.rsplit(" ", 1)[1])
        if len(data) != length:
            raise VMError(f"the engine gave {len(data)} EEPROM bytes instead of {length}")
        return data

    def eeprom_write(self, address: int, data: bytes) -> None:
        """Set the emulated chip directly, without the guest."""
        self._check_range(address, len(data))
        with self.reserve("write EEPROM"):
            self._require()
            self._set_eeprom(address, data)

    def _set_eeprom(self, address: int, data: bytes) -> None:
        if data:
            reply = self._engine.monitor.checked(f"cic_e2p set {address:#x} {data.hex()}")
            if reply != f"cic_e2p: OK set {len(data)}":
                raise VMError(f"incomplete EEPROM write: {reply}")

    @staticmethod
    def _check_range(address: int, length: int) -> None:
        if not (0 <= address and 0 < length and address + length <= EEPROM_SIZE):
            raise VMError(f"outside the {EEPROM_SIZE}-byte EEPROM")

    def eeprom_faults(self, directives: str) -> None:
        """Arm faults for the guest's next writes and restart the trace. Empty: none."""
        if not FAULTS.fullmatch(directives):
            raise VMError(f"not a valid fault: {directives}")
        faults = " ".join(directives.split())
        if len(faults.encode()) > FAULT_BYTES:
            raise VMError("too many faults at once")
        self._require().monitor.checked(f"cic_e2p arm {faults}".rstrip())

    def eeprom_trace(self) -> list[str]:
        return self._require().monitor.checked("cic_e2p trace").splitlines()[:-1]

    def set_warp(self, on: bool) -> None:
        """Skip the virtual time the guest spends idle."""
        self._require().monitor.checked(f"cic_warp {'on' if on else 'off'}")
        self.warp = on

    def counters(self) -> dict[str, int]:
        reply = self._require().monitor("cic_stats")
        return {key: int(value) for key, value in re.findall(r"(\w+)=(\d+)", reply)}

