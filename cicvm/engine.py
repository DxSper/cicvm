"""The QEMU process and its monitor."""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path

import psutil

from . import disk, image
from .loopback import LOOPBACK, free_ports
from .paths import Paths

IFS_ADDRESS = 0x08010000
ENTRY_POINT = 0x880138E0
DISK_ADDRESS = 0x60000000       # the disk is memory that the CIC does not know of
LOG, FRAME = "console.log", "frame.rgb"      # in the run directory
RAM_MB = 384
JIT_CACHE_MB = 96
START_TIMEOUT = 120
STOP_TIMEOUT = 60               # seconds; a computer short of memory is slow to free it
USAGE_INTERVAL, USAGE_PERIOD = 0.9, 60
# Ties the guest's clock to the instructions it runs: 4 ns each, idle time skipped.
STEADY_CLOCK = "shift=2,sleep=off"


class EngineError(RuntimeError):
    pass


class Monitor:
    """Run one monitor command at a time over QMP, without the terminal's line editor."""

    def __init__(self, connection: socket.socket):
        self._socket = connection
        self._lock = threading.Lock()
        self._pending = bytearray()
        try:
            if "QMP" not in self._read(START_TIMEOUT):
                raise EngineError("no QMP greeting from the engine")
            self._execute("qmp_capabilities", {}, START_TIMEOUT)
        except Exception:
            self.close()
            raise

    def _read(self, timeout: float) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("timed out")
            if (end := self._pending.find(b"\n")) >= 0:
                line = self._pending[:end]
                del self._pending[:end + 1]
                try:
                    reply = json.loads(line)
                except ValueError as e:
                    raise EngineError("invalid QMP reply") from e
                if not isinstance(reply, dict):
                    raise EngineError("invalid QMP reply")
                if "event" not in reply:
                    return reply
                continue
            self._socket.settimeout(left)
            chunk = self._socket.recv(65536)
            if not chunk:
                raise EngineError("the engine closed its monitor")
            self._pending.extend(chunk)

    def _execute(self, name: str, arguments: dict, timeout: float):
        request = json.dumps({"execute": name, "arguments": arguments}).encode()
        self._socket.settimeout(timeout)
        self._socket.sendall(request + b"\n")
        reply = self._read(timeout)
        if "error" in reply:
            raise EngineError(reply["error"]["desc"])
        if "return" not in reply:
            raise EngineError("missing QMP result")
        return reply["return"]

    def __call__(self, command: str, timeout: float = 120) -> str:
        with self._lock:
            try:
                reply = self._execute("human-monitor-command", {"command-line": command}, timeout)
            except OSError as e:
                self._socket.close()    # a late reply would answer the next command
                raise EngineError(f"the engine did not answer {command.split()[0]}: {e}") from e
        return reply.replace("\r", "").strip()

    def checked(self, command: str) -> str:
        """For the cic_* commands, which report OK or ERROR."""
        reply = self(command)
        if f"{command.split()[0]}: OK" not in reply:
            raise EngineError(reply or f"no reply to {command}")
        return reply

    def add_drive(self, name: str, image: Path) -> None:
        """Quote the whole option string for the monitor and commas inside it for the block driver."""
        options = f"if=none,id={name},file={_quote(_drive_path(image))},format=raw"
        reply = self(f"drive_add 0 {json.dumps(options, ensure_ascii=False)}")
        if reply.splitlines()[-1:] != ["OK"]:
            raise EngineError(reply or f"the engine did not open {image}")

    def close(self) -> None:
        self._socket.close()


def _kill_with_parent(process: subprocess.Popen) -> Callable[[], None]:
    """A crash of this program must not leave a hidden VM running. Return what frees the job."""
    if os.name != "nt":
        return lambda: None
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.CreateJobObjectW.restype = ctypes.c_void_p
    job = kernel32.CreateJobObjectW(None, None)
    # JOBOBJECT_EXTENDED_LIMIT_INFORMATION: LimitFlags follows two 64-bit times.
    info = (ctypes.c_uint32 * ((144 if sys.maxsize > 2**32 else 112) // 4))()
    info[4] = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    kernel32.SetInformationJobObject(ctypes.c_void_p(job), 9, info, ctypes.sizeof(info))
    kernel32.AssignProcessToJobObject(ctypes.c_void_p(job), ctypes.c_void_p(int(process._handle)))
    return lambda: kernel32.CloseHandle(ctypes.c_void_p(job))


class Engine:
    """One running QEMU. What the guest writes to its flash and disk stays in its memory."""

    def __init__(self, paths: Paths, rundir: Path, car_in: int, car_out: int,
                 boot: bool = False, flash: Path | None = None,
                 disk_image: Path | None = None):
        """Without `boot`, the engine waits, with an empty memory, for the snapshot to read."""
        self._output = rundir / "engine.log"
        self._free_job = lambda: None
        self._usage_lock = threading.Lock()
        self._usage = {"cores": 0.0, "memory": 0}
        self._samples = deque([(time.monotonic(), 0.0)])     # time, processor seconds used
        self.gps_port, self.shell_port, self.video_port = free_ports(3)
        env = {k: v for k, v in os.environ.items() if not k.startswith("CIC_")}
        env |= {
            "CIC_NORESET": "1", "CIC_FLASH_VOLATILE": "1", "CIC_FRAME": str(rundir / FRAME),
            "CIC_DISK_MB": str(disk.SIZE_MB),
            "CIC_INPUT": f"{LOOPBACK}:{car_in}", "CIC_OUTPUT": f"{LOOPBACK}:{car_out}",
        }
        flags = 0
        if os.name == "nt":
            flags = subprocess.CREATE_NO_WINDOW
        with socket.create_server((LOOPBACK, 0)) as listener:       # the engine calls when it is up
            command = self._command(paths, rundir, listener.getsockname()[1], boot, flash, disk_image)
            with open(self._output, "wb") as out:
                self._process = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL,
                                                 stdout=out, stderr=out, creationflags=flags)
            try:
                self._stats = psutil.Process(self._process.pid)
                self._free_job = _kill_with_parent(self._process)
                self.monitor = Monitor(self._answer(listener))
            except (OSError, EngineError, psutil.Error) as e:
                self.stop()
                raise EngineError(self.last_words() or str(e)) from e

    def _command(self, paths: Paths, rundir: Path, monitor: int, boot: bool,
                 flash: Path | None, disk_image: Path | None) -> list[str]:
        serial = "socket,id={id},host=127.0.0.1,port={port},server=on,wait=off"
        command = [
            str(paths.engine), "-M", "cic", "-m", str(RAM_MB), "-display", "none",
            "-accel", f"tcg,tb-size={JIT_CACHE_MB}",
            "-qmp", f"tcp:{LOOPBACK}:{monitor}",
            "-chardev", serial.format(id="gps", port=self.gps_port), "-serial", "chardev:gps",
            "-chardev", serial.format(id="shell", port=self.shell_port), "-serial", "chardev:shell",
            "-serial", f"file:{(rundir / LOG).as_posix()}",
            "-chardev", serial.format(id="video", port=self.video_port),
        ]
        if boot:
            ifs = image.prepare(paths.ifs, rundir)
            command += [
                "-icount", STEADY_CLOCK,
                "-drive", f"if=pflash,format=raw,file={_quote(flash or paths.flash)}",
                "-device", f"loader,file={_quote(ifs)},addr={IFS_ADDRESS:#x},force-raw=on",
                "-device", f"loader,addr={ENTRY_POINT:#x},cpu-num=0",
            ]
            if disk_image:
                command += ["-device", f"loader,file={_quote(disk_image)},addr={DISK_ADDRESS:#x},force-raw=on"]
        else:
            command += ["-S"]
        return command

    def _answer(self, listener: socket.socket) -> socket.socket:
        listener.settimeout(0.2)
        deadline = time.monotonic() + START_TIMEOUT
        while time.monotonic() < deadline:
            with contextlib.suppress(TimeoutError):
                connection, _ = listener.accept()
                connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                return connection
            if not self.alive:
                raise EngineError("the engine stopped")
        raise EngineError(f"the engine did not start in {START_TIMEOUT} s")

    @property
    def alive(self) -> bool:
        return self._process.poll() is None

    def last_words(self) -> str:
        lines = self._output.read_text(errors="replace").strip().splitlines()
        return lines[-1][:300] if lines else ""

    def usage(self) -> dict:
        """Processor use in cores, averaged over the last minute, and memory in MB."""
        now, samples = time.monotonic(), self._samples
        with self._usage_lock, contextlib.suppress(psutil.Error):
            if now - samples[-1][0] > USAGE_INTERVAL:
                times = self._stats.cpu_times()
                samples.append((now, times.user + times.system))
                while samples[1][0] <= now - USAGE_PERIOD:
                    samples.popleft()
                (start, before), (_, used) = samples[0], samples[-1]
                self._usage = {"cores": round((used - before) / (now - start), 2),
                               "memory": self._stats.memory_info().rss >> 20}
        return self._usage

    def stop(self) -> None:
        if self.alive:
            self._process.kill()
        try:
            self._process.wait(STOP_TIMEOUT)
        finally:
            free, self._free_job = self._free_job, lambda: None
            free()
        if hasattr(self, "monitor"):
            self.monitor.close()


def _quote(path: Path) -> str:
    return path.as_posix().replace(",", ",,")


def _drive_path(path: Path) -> Path:
    """The Windows block driver opens the monitor's UTF-8 bytes with the system code page."""
    if os.name == "nt" and not str(path).isascii() and ctypes.windll.kernel32.GetACP() != 65001:
        short = ctypes.create_unicode_buffer(32768)
        size = ctypes.windll.kernel32.GetShortPathNameW(str(path), short, len(short))
        if 0 < size < len(short) and short.value.isascii():
            return Path(short.value)
        raise EngineError(f"the engine needs an ASCII path for {path.name}, move the image or plug a folder")
    return path
