"""Client for the local service. Starts the service when it is not running."""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import quote, urlencode

from .limits import valid_snapshot
from .locks import try_lock
from .paths import VM_NAME, Paths
from .phone import ANDROID_AUTO

HOST = "127.0.0.1"
DEFAULT_PORT = 7785
START_TIMEOUT = 20
HEALTH_TIMEOUT = 3
RIVAL_TIMEOUT = 3      # another client may have started the service first
STOP_TIMEOUT = 5
CAPTURE_LOG = 64 * 1024
CAPTURE_TIMEOUT = 3


def _port_free(port: int) -> bool:
    """A refused connection on Windows can take two seconds. An unused local port binds at once."""
    with socket.socket() as test:
        if os.name == "nt":
            test.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            test.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            test.bind((HOST, port))
        except OSError:
            return False
        return True


class ApiError(RuntimeError):
    def __init__(self, status: int, body: dict):
        super().__init__(body.get("error") or f"the service answered {status}")
        self.status = status
        self.output = body.get("output", "")


class Client:
    """`agent` is the name shown next to every operation in the activity log."""

    def __init__(self, vm: str = "default", agent: str = "", port: int | None = None, *, read_timeout: float = 1000):
        try:
            self.port = int(os.environ.get("CICVM_PORT", DEFAULT_PORT)) if port is None else port
            if not 1 <= self.port <= 65535:
                raise ValueError
        except ValueError:
            raise ValueError("CICVM_PORT must be an integer from 1 to 65535") from None
        self.url = f"http://{HOST}:{self.port}"
        self.vm = vm
        self.agent = agent
        self.read_timeout = read_timeout

    # ---- transport

    def running(self) -> bool:
        if os.name == "nt" and _port_free(self.port):
            return False
        try:
            health = self.health()
        except ConnectionRefusedError:
            return False
        except TimeoutError as e:
            raise TimeoutError(f"the service on port {self.port} did not answer in {HEALTH_TIMEOUT} s") from e
        except ValueError:
            health = None
        fields = ("version", "home", "engine", "firmware")
        if (not isinstance(health, dict) or not isinstance(health.get("problems"), list)
                or not all(isinstance(health.get(k), str) and health[k] for k in fields)):
            raise ConnectionError(f"the service on port {self.port} did not return a cicvm health report")
        if wanted := os.environ.get("CICVM_HOME"):
            actual = Path(health["home"])
            if Path(wanted) != actual and Path(wanted).resolve() != actual.resolve():
                raise ConnectionError(f"CICVM_HOME is {wanted} but the service on port {self.port} uses {actual}. "
                                      "Choose a separate CICVM_PORT for each home")
        return True

    def ensure_service(self) -> None:
        if self.running():
            return
        home = Paths.locate().home
        home.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + START_TIMEOUT
        with (home / f".service-{self.port}.lock").open("a+b") as lock:
            while not try_lock(lock):
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"another client is still starting the service on port {self.port}")
                time.sleep(0.05)
            if not self.running():
                self._start_service(home)

    def _start_service(self, home: Path) -> None:
        # The service starts in its own home, so make relative paths independent of the new directory.
        env = os.environ.copy()
        for key in ("CICVM_HOME", "CICVM_ENGINE", "CICVM_FIRMWARE"):
            if value := env.get(key):
                env[key] = os.path.abspath(value)
        env["CICVM_STARTED_BY"] = str(os.getpid())
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        with open(home / "service.log", "ab") as log:
            process = subprocess.Popen(
                [sys.executable, "-m", "cicvm", "serve", "--port", str(self.port)],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd=home,
                creationflags=flags, start_new_session=os.name != "nt", env=env)
        deadline = time.monotonic() + START_TIMEOUT
        while not self.running():
            if process.poll() is not None:
                deadline = min(deadline, time.monotonic() + RIVAL_TIMEOUT)
            if time.monotonic() > deadline:
                raise ConnectionError(f"the service did not start, see {home / 'service.log'}")
            time.sleep(0.1)

    @contextlib.contextmanager
    def _open(self, method: str, path: str, body: dict | None = None, *,
              if_none_match: str | None = None) -> Iterator[http.client.HTTPResponse]:
        timeout = HEALTH_TIMEOUT if path == "/api/health" else self.read_timeout
        connection = http.client.HTTPConnection(HOST, self.port, timeout=timeout if method == "GET" else None)
        try:
            headers = {"Content-Type": "application/json", "X-Agent": self.agent}
            if if_none_match:
                headers["If-None-Match"] = if_none_match
            connection.request(method, path, None if body is None else json.dumps(body), headers)
            response = connection.getresponse()
            if response.status >= 400:
                try:
                    details = json.loads(response.read())
                except ValueError:
                    details = None
                if not isinstance(details, dict):
                    details = {}
                if response.status == 422 and isinstance(details.get("detail"), list):
                    details["error"] = "; ".join(d["msg"] for d in details["detail"])
                raise ApiError(response.status, details)
            yield response
        finally:
            connection.close()

    def _request(self, method: str, path: str, body: dict | None = None) -> bytes:
        with self._open(method, path, body) as response:
            return response.read()

    def call(self, method: str, path: str, body: dict | None = None):
        return json.loads(self._request(method, path, body))

    def _vm(self, method: str, path: str = "", body: dict | None = None, **query):
        query = {k: v for k, v in query.items() if v is not None}
        suffix = f"?{urlencode(query)}" if query else ""
        return self.call(method, f"/api/vms/{quote(self.vm, safe='')}{path}{suffix}", body)

    # ---- service

    def health(self) -> dict:
        return self.call("GET", "/api/health")

    def list(self) -> list[dict]:
        return self.call("GET", "/api/vms")

    def activity(self, all_vms: bool = False) -> list[dict]:
        return self.call("GET", "/api/activity" + ("" if all_vms else f"?vm={quote(self.vm, safe='')}"))

    def quit(self) -> None:
        """Wait for the standalone service to release its files as well as its port."""
        reply = self.call("POST", "/api/quit")
        deadline = time.monotonic() + STOP_TIMEOUT
        pid = reply.get("pid") if isinstance(reply, dict) else None
        if type(pid) is int and 0 < pid <= 0x7FFFFFFF and pid != os.getpid():
            import psutil

            try:
                psutil.Process(pid).wait(timeout=max(0, deadline - time.monotonic()))
            except psutil.NoSuchProcess:
                pass
            except psutil.TimeoutExpired as e:
                raise TimeoutError(f"the service on port {self.port} did not exit in {STOP_TIMEOUT} s") from e
            except psutil.AccessDenied as e:
                raise PermissionError(f"cannot wait for the service on port {self.port} to exit") from e
        # Older and embedded services do not provide a process ID.
        while not _port_free(self.port):
            if time.monotonic() >= deadline:
                raise TimeoutError(f"the service did not release port {self.port} in {STOP_TIMEOUT} s")
            time.sleep(0.025)

    # ---- one VM

    def status(self) -> dict:
        return self._vm("GET")

    def start(self, cold: bool = False, *, snapshot: str | None = None) -> dict:
        """Start from the shared ready state or directly from a named snapshot."""
        if snapshot is not None:
            if cold:
                raise ValueError("cannot boot cold and start from a snapshot")
            if not valid_snapshot(snapshot):
                raise ValueError(f"not a valid snapshot name: {snapshot}")
            # A distinct route keeps older services from silently ignoring the requested state.
            return self._vm("POST", f"/snapshots/{quote(snapshot, safe='')}/start")
        return self._vm("POST", "/start", {"cold": cold})

    def reboot(self) -> dict:
        return self._vm("POST", "/reboot")

    def pause(self) -> None:
        """Freeze the VM. The next operation resumes it."""
        self._vm("POST", "/pause")

    def resume(self) -> None:
        self._vm("POST", "/resume")

    def stop(self) -> None:
        self._vm("DELETE")

    def run(self, command: str, timeout: float = 60) -> tuple[str, int]:
        """Run a command in the guest's root shell. Return (output, exit status)."""
        reply = self._vm("POST", "/run", {"command": command, "timeout": timeout})
        return reply["output"], reply["status"]

    def push(self, source: Path | str, target: str) -> None:
        """Copy a file or a folder of this computer into the CIC."""
        self._vm("POST", "/push", {"source": str(Path(source).resolve()), "target": target})

    def pull(self, source: str, target: Path | str = ".") -> Path:
        """Copy a file or a folder of the CIC to this computer. Return where it is."""
        return Path(self._vm("POST", "/pull", {"source": source, "target": str(Path(target).resolve())})["path"])

    def changes(self) -> dict[str, list]:
        """What differs in the flash, disk and EEPROM from the last snapshot saved or loaded."""
        return self._vm("GET", "/changes")

    def log(self, start: int = 0) -> tuple[str, int]:
        reply = self._vm("GET", "/log", **{"from": start})
        return reply["text"], reply["offset"]

    def wait(self, pattern: str, start: int | None = None, timeout: float = 60) -> tuple[str | None, int]:
        reply = self._vm("GET", "/wait", pattern=pattern, timeout=timeout, **{"from": start})
        return reply["line"], reply["offset"]

    def screenshot(self) -> bytes:
        return self._request("GET", f"/api/vms/{quote(self.vm)}/screen.png")

    def screenshot_if_changed(self, etag: str | None = None) -> tuple[bytes | None, str | None]:
        """Return (PNG, ETag). Pass the previous ETag to get (None, ETag) for an unchanged frame."""
        with self._open("GET", f"/api/vms/{quote(self.vm)}/screen.png", if_none_match=etag) as response:
            if response.status == 304:
                if not etag:
                    raise ConnectionError("the service did not return an initial screenshot")
                return None, etag
            return response.read(), response.getheader("ETag")

    def capture(self, directory: str | Path, label: str = "") -> Path:
        """Save the current screen, log tail and status in a new folder without changing the VM."""
        import tempfile

        root = Path(directory).resolve()
        root.mkdir(exist_ok=True, parents=True)
        prefix = self.vm if VM_NAME.fullmatch(self.vm) else "cicvm"
        folder = Path(tempfile.mkdtemp(prefix=prefix + "-", dir=root))
        reader = Client(self.vm, self.agent, self.port, read_timeout=CAPTURE_TIMEOUT)
        errors: dict[str, str] = {}
        info = {"vm": self.vm, "label": label, "time": time.time(), "errors": errors}
        # A failed start may leave only some of these available.
        try:
            status = reader.status()
            info.update({k: status[k] for k in ("state", "paused", "log", "uptime", "cores", "memory") if k in status})
        except (ApiError, OSError, http.client.HTTPException, ValueError) as e:
            errors["status"] = str(e)
        try:
            (folder / "screen.png").write_bytes(reader.screenshot())
        except (ApiError, OSError, http.client.HTTPException, ValueError) as e:
            errors["screen"] = str(e)
        try:
            text, _ = reader.log(max(0, info.get("log", 0) - CAPTURE_LOG))
            (folder / "log.txt").write_text(text[-CAPTURE_LOG:], encoding="utf-8", newline="\n")
        except (ApiError, OSError, http.client.HTTPException, ValueError) as e:
            errors["log"] = str(e)
        (folder / "status.json").write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
        return folder

    def video(self, timeout: float = 60) -> Iterator[bytes]:
        """The H.264 stream the CIC sends to its video decoder, until it stops playing."""
        with self._open("GET", f"/api/vms/{quote(self.vm)}/video?timeout={timeout}") as response:
            while data := response.read1():
                yield data

    def press(self, key: str, hold: float = 0.1) -> None:
        self._vm("POST", "/input", {"key": key, "hold": hold})

    def turn(self, steps: int, part_of: str = "") -> None:
        self._vm("POST", "/input", {"turn": steps, "part_of": part_of})

    def volume(self, steps: int) -> None:
        self._vm("POST", "/input", {"volume": steps})

    def drive(self, **values: float) -> dict[str, float]:
        """Change `speed`, `range`, `consumption` or `average_speed`. Returns all of them."""
        return self._vm("POST", "/car", values)

    def most(self, block: int, instance: int, function: int, data: bytes, part_of: str = "") -> None:
        """Send a MOST status message, as a device of the car."""
        self._vm("POST", "/most", {"block": block, "instance": instance, "function": function, "data": data.hex(),
                                   "part_of": part_of})

    def traffic(self, start: int | None = None) -> tuple[list[dict], int]:
        """The MOST messages from number `start` in both directions, and the number of the next one."""
        reply = self._vm("GET", "/most", **{"from": start})
        return reply["messages"], reply["offset"]

    def connect(self, ports: list[tuple[int, int]] = ()) -> dict:
        """Plug a network adapter. `ports`: (port of this computer or 0 for any, port of the CIC)."""
        return self._vm("POST", "/network", {"ports": list(ports)})

    def disconnect(self) -> None:
        self._vm("DELETE", "/network")

    def plug_phone(self, target: tuple[str, int] = ANDROID_AUTO) -> dict:
        """Plug an Android phone. The TCP server at this address plays its application."""
        return self._vm("POST", "/phone", {"host": target[0], "port": target[1]})

    def unplug_phone(self) -> None:
        self._vm("DELETE", "/phone")

    def plug(self, path: Path | str, usb0: bool = False) -> dict:
        return self._vm("POST", "/usb", {"path": str(Path(path).resolve()), "usb0": usb0})

    def unplug(self) -> None:
        self._vm("DELETE", "/usb")

    def stick_files(self) -> list[dict]:
        return self._vm("GET", "/usb/files")

    def stick_file(self, path: str) -> bytes:
        return self._request("GET", f"/api/vms/{quote(self.vm)}/usb/files/{quote(path)}")

    def snapshots(self) -> dict:
        return self._vm("GET", "/snapshots")

    def verify_snapshot(self, name: str) -> dict:
        """Check both files without loading the snapshot."""
        return self._vm("GET", f"/snapshots/{quote(name, safe='')}/verify")

    def save(self, name: str) -> None:
        self._vm("POST", "/snapshots", {"name": name})

    def restore(self, name: str) -> int:
        """Return how long it took, in milliseconds."""
        return self._vm("POST", f"/snapshots/{quote(name)}/restore")["ms"]

    def delete_snapshot(self, name: str) -> None:
        self._vm("DELETE", f"/snapshots/{quote(name)}")

    def eeprom_read(self, address: int, length: int) -> bytes:
        return bytes.fromhex(self._vm("GET", "/eeprom", address=address, length=length)["data"])

    def eeprom_write(self, address: int, data: bytes) -> None:
        self._vm("PUT", "/eeprom", {"address": address, "data": data.hex()})

    def eeprom_faults(self, directives: str = "") -> None:
        self._vm("PUT", "/eeprom/faults", {"directives": directives})

    def eeprom_trace(self) -> list[str]:
        return self._vm("GET", "/eeprom/trace")

    def set_warp(self, on: bool) -> None:
        self._vm("PUT", "/warp", {"on": on})

    def counters(self) -> dict[str, int]:
        return self._vm("GET", "/stats")
