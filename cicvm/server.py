"""Local HTTP API and web interface. Interactive reference at /docs."""

from __future__ import annotations

import asyncio
import contextlib
import shlex
from pathlib import Path
from tarfile import TarError
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, Header, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from .car import KEYS, MAX_DATA
from .engine import EngineError
from .fat import FatError
from .fleet import Fleet, UnknownVM
from .guest import CommandTimeout, ShellError
from .limits import MAX_AGENT, MAX_HOLD, MAX_TURN, MAX_VOLUME, MAX_WAIT, TRIP_LIMITS
from .paths import PACKAGE, Paths, SetupError
from .phone import ANDROID_AUTO
from .vm import VM, VMError

LOOPBACK = {"127.0.0.1", "localhost", "::1"}
FRAME_INTERVAL = 1 / 15
STATUS_INTERVAL = 1.0
LOG_BACKLOG = 256 * 1024

Agent = Annotated[str, Header(alias="X-Agent", max_length=MAX_AGENT)]
RunId = Annotated[str | None, Header(alias="X-Cicvm-Run", description="run_id from the VM status")]
ERROR_STATUS = {UnknownVM: 404, VMError: 409, SetupError: 503, ShellError: 502, EngineError: 502,
                FatError: 422, FileNotFoundError: 404, OSError: 500, TarError: 500}


class Start(BaseModel):
    cold: bool = False


class Command(BaseModel):
    command: str
    timeout: float = Field(60, gt=0, le=MAX_WAIT)


PartOf = Annotated[str, Field(max_length=200, description="longer command, which the activity shows once instead")]


class Input(BaseModel):
    turn: int = Field(0, ge=-MAX_TURN, le=MAX_TURN)
    volume: int = Field(0, ge=-MAX_VOLUME, le=MAX_VOLUME)
    key: Literal[tuple(KEYS)] | None = None
    hold: float = Field(0.1, gt=0, le=MAX_HOLD)
    part_of: PartOf = ""


class Trip(BaseModel):
    speed: float | None = Field(None, ge=0, allow_inf_nan=False, le=TRIP_LIMITS["speed"], description="km/h")
    range: float | None = Field(None, ge=0, allow_inf_nan=False, le=TRIP_LIMITS["range"], description="km")
    consumption: float | None = Field(None, ge=0, allow_inf_nan=False, le=TRIP_LIMITS["consumption"],
                                      description="average, l/100 km")
    average_speed: float | None = Field(None, ge=0, allow_inf_nan=False, le=TRIP_LIMITS["average_speed"],
                                        description="km/h")


class Message(BaseModel):
    block: int = Field(ge=0, le=0xFF)
    instance: int = Field(ge=0, le=0xFF)
    function: int = Field(ge=0, le=0xFFF)
    data: str = Field("", pattern=r"^([0-9A-Fa-f]{2})*$", max_length=2 * MAX_DATA, description="hexadecimal")
    part_of: PartOf = ""


class Stick(BaseModel):
    path: str
    usb0: bool = False


class Push(BaseModel):
    source: Path = Field(description="file or folder of this computer")
    target: str = Field(description="path in the CIC")


class Pull(BaseModel):
    source: str = Field(description="file or folder of the CIC")
    target: Path = Field(description="path on this computer")


Port = Annotated[int, Field(ge=0, le=65535)]


class Network(BaseModel):
    ports: list[tuple[Port, Port]] = Field([], description="[port of this computer or 0 for any, port of the CIC]")


class PhoneApplication(BaseModel):
    host: str = Field(ANDROID_AUTO[0], pattern=r"^[\w.-]+$")
    port: Annotated[int, Field(ge=1, le=65535)] = ANDROID_AUTO[1]


class SnapshotName(BaseModel):
    name: str


class EepromData(BaseModel):
    address: int
    data: str = Field(description="hexadecimal")


class Faults(BaseModel):
    directives: str = ""


class Warp(BaseModel):
    on: bool


def request_allowed(headers) -> bool:
    """Keep other web sites open in the same browser away from the VMs.

    The Host check defeats DNS rebinding, the Origin check cross-site requests.
    """
    host = headers.get("host", "")
    if urlsplit(f"//{host}").hostname not in LOOPBACK:
        return False
    origin = headers.get("origin")
    return origin is None or urlsplit(origin).netloc == host


def create_app(paths: Paths | None = None, on_quit=lambda: None) -> FastAPI:
    fleet = Fleet(paths or Paths.locate())

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI):
        yield
        fleet.stop_all()

    app = FastAPI(title="cicvm", version=__version__, lifespan=lifespan,
                  description="Drive BMW CIC virtual machines. Every route has a `cicvm` command.")
    app.state.fleet = fleet

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if not request_allowed(request.headers):
            return JSONResponse({"error": "forbidden"}, 403)
        return await call_next(request)

    def failure(_: Request, error: Exception) -> JSONResponse:
        status = next(code for kind, code in ERROR_STATUS.items() if isinstance(error, kind))
        body = {"error": str(error)}
        if isinstance(error, CommandTimeout):
            status, body["output"] = 504, error.output
        return JSONResponse(body, status)

    for kind in ERROR_STATUS:
        app.add_exception_handler(kind, failure)

    def do(name: str, agent: str, command: str, part_of: str = ""):
        target = "" if name == "default" else f"-n {name} "
        return fleet.record(name, agent, f"cicvm {target}{part_of or command}", bool(part_of))

    # ---- service

    @app.get("/api/health", tags=["service"])
    def health() -> dict:
        p = fleet.paths
        return {"version": __version__, "problems": p.problems(), "engine": str(p.engine.absolute()),
                "firmware": str(p.firmware.absolute()), "home": str(p.home.absolute()), "keys": list(KEYS)}

    @app.get("/api/activity", tags=["service"])
    def activity(vm: str | None = None) -> list[dict]:
        return fleet.activity(vm)

    @app.post("/api/quit", tags=["service"])
    def quit_service() -> dict:
        fleet.stop_all()
        on_quit()
        return {}

    # ---- power

    @app.get("/api/vms", tags=["power"])
    def vms() -> list[dict]:
        return [vm.status() for vm in fleet.list()]

    @app.get("/api/vms/{name}", tags=["power"])
    def status(name: str) -> dict:
        return fleet.get(name).status()

    @app.post("/api/vms/{name}/start", tags=["power"])
    def start(name: str, body: Start | None = None, agent: Agent = "") -> dict:
        """Returns once the display and the shell are usable: seconds from a snapshot, minutes when cold."""
        vm, cold = fleet.get(name, create=True), bool(body and body.cold)
        with do(name, agent, "up" + " --cold" * cold):
            vm.start(cold)
        return vm.status()

    @app.post("/api/vms/{name}/reboot", tags=["power"])
    def reboot(name: str, agent: Agent = "") -> dict:
        vm = fleet.get(name)
        with do(name, agent, "reboot"):
            vm.reboot()
        return vm.status()

    @app.post("/api/vms/{name}/snapshots/{snapshot}/start", tags=["power", "snapshots"])
    def start_snapshot(name: str, snapshot: str, agent: Agent = "") -> dict:
        """Start a stopped VM directly from the selected snapshot. Never fall back to another state."""
        vm = fleet.get(name, create=True)
        with do(name, agent, f"up --snapshot {snapshot}"):
            vm.start(snapshot=snapshot)
        return vm.status()

    @app.post("/api/vms/{name}/pause", tags=["power"])
    def pause(name: str, agent: Agent = "") -> dict:
        """Freeze the VM: it uses no processor until the next operation, which resumes it."""
        with do(name, agent, "pause"):
            fleet.get(name).pause()
        return {}

    @app.post("/api/vms/{name}/resume", tags=["power"])
    def resume(name: str, agent: Agent = "") -> dict:
        with do(name, agent, "resume"):
            fleet.get(name).resume()
        return {}

    @app.delete("/api/vms/{name}", tags=["power"])
    def stop(name: str, agent: Agent = "") -> dict:
        with do(name, agent, "down"):
            fleet.remove(name)
        return {}

    # ---- shell, log, display, input

    @app.post("/api/vms/{name}/run", tags=["guest"])
    def run(name: str, body: Command, agent: Agent = "", run_id: RunId = None) -> dict:
        """Run a command in the guest's root shell."""
        with do(name, agent, f"sh {shlex.quote(body.command)}") as event:
            output, code = fleet.get(name).run(body.command, body.timeout, run_id=run_id)
            event["detail"] = f"status {code}" if code else ""
        return {"output": output, "status": code}

    @app.post("/api/vms/{name}/push", tags=["guest"])
    def push(name: str, body: Push, agent: Agent = "") -> dict:
        """Copy a file or a folder of this computer into the CIC."""
        with do(name, agent, f"push {shlex.quote(str(body.source))} {shlex.quote(body.target)}"):
            fleet.get(name).push(body.source, body.target)
        return {}

    @app.post("/api/vms/{name}/pull", tags=["guest"])
    def pull(name: str, body: Pull, agent: Agent = "") -> dict:
        """Copy a file or a folder of the CIC to this computer."""
        with do(name, agent, f"pull {shlex.quote(body.source)} {shlex.quote(str(body.target))}"):
            return {"path": str(fleet.get(name).pull(body.source, body.target))}

    @app.get("/api/vms/{name}/changes", tags=["guest"])
    def changes(name: str, agent: Agent = "") -> dict:
        """Files of the flash and EEPROM ranges that differ from the last snapshot saved or loaded."""
        with do(name, agent, "changes"):
            return fleet.get(name).changes()

    @app.get("/api/vms/{name}/log", tags=["guest"])
    def log(name: str, start: Annotated[int, Query(alias="from")] = 0) -> dict:
        text, offset = fleet.get(name).console.read(start)
        return {"text": text, "offset": offset}

    @app.get("/api/vms/{name}/wait", tags=["guest"])
    def wait(name: str, pattern: str, start: Annotated[int | None, Query(alias="from")] = None,
             timeout: Annotated[float, Query(gt=0, le=MAX_WAIT)] = 60, agent: Agent = "") -> dict:
        """Block until a log line matches a regular expression. Without `from`, only new lines count."""
        vm = fleet.get(name)
        with do(name, agent, f"wait {shlex.quote(pattern)}") as event:
            begin = vm.console.size() if start is None else start
            if vm.paused:
                vm.resume()
            line, offset = vm.console.wait(pattern, begin, timeout, lambda: vm.alive)
            if line is None:
                event["state"], event["detail"] = "failed", "no match"
        return {"matched": line is not None, "line": line, "offset": offset}

    @app.get("/api/vms/{name}/screen.png", tags=["guest"],
             responses={304: {"description": "Unchanged frame"}})
    def screen(name: str, if_none_match: Annotated[str | None, Header()] = None) -> Response:
        """Return the display as a PNG. Send its ETag in If-None-Match to skip unchanged images."""
        vm = fleet.get(name)
        display = vm.display if vm.alive else None
        launch = vm.run_id
        sequence, image = display.png_frame() if display else (-1, None)
        if image is None or not vm.alive or display is not vm.display or launch != vm.run_id:
            raise VMError("nothing on the display yet")
        tag = f'"{launch}-{sequence}"'
        headers = {"ETag": tag, "Cache-Control": "no-store"}
        if if_none_match and any(t.strip().removeprefix("W/") in ("*", tag) for t in if_none_match.split(",")):
            return Response(status_code=304, headers=headers)
        return Response(image, media_type="image/png", headers=headers)

    @app.get("/api/vms/{name}/video", tags=["guest"])
    def video(name: str, timeout: Annotated[float, Query(gt=0, le=MAX_WAIT)] = 60) -> StreamingResponse:
        """What the CIC sends to its video decoder, as an H.264 stream, until it stops playing."""
        viewer = fleet.get(name).watch_video()
        first = viewer.next(timeout)
        if first is None:
            viewer.close()
            raise VMError("the CIC plays no video")
        return StreamingResponse(viewer.units(first), media_type="video/h264")

    @app.post("/api/vms/{name}/input", tags=["guest"])
    def send_input(name: str, body: Input, agent: Agent = "", run_id: RunId = None) -> dict:
        """Turn the iDrive knob, then the volume knob, then press a key."""
        vm = fleet.get(name)
        if body.turn:
            with do(name, agent, f"turn {body.turn:+}", body.part_of):
                vm.turn(body.turn, run_id=run_id)
        if body.volume:
            with do(name, agent, f"volume {body.volume:+}", body.part_of):
                vm.volume(body.volume, run_id=run_id)
        if body.key:
            with do(name, agent, f"key {body.key}", body.part_of):
                vm.press(body.key, body.hold, run_id=run_id)
        return {}

    @app.post("/api/vms/{name}/car", tags=["guest"])
    def drive(name: str, body: Trip, agent: Agent = "", run_id: RunId = None) -> dict:
        """Change what the car tells about its trip. Returns all of it."""
        values = body.model_dump(exclude_none=True)
        if not values:
            return fleet.get(name).drive()
        with do(name, agent, " ".join(["car", *(f"{key}={value:g}" for key, value in values.items())])):
            return fleet.get(name).drive(run_id=run_id, **values)

    @app.post("/api/vms/{name}/most", tags=["guest"])
    def most(name: str, body: Message, agent: Agent = "") -> dict:
        """Send a MOST status message to the CIC, as a device of the car."""
        with do(name, agent, f"most {body.block:02X}:{body.instance:02X} {body.function:03X} {body.data}".rstrip(),
                body.part_of):
            fleet.get(name).most(body.block, body.instance, body.function, bytes.fromhex(body.data))
        return {}

    @app.get("/api/vms/{name}/most", tags=["guest"])
    def traffic(name: str, start: Annotated[int | None, Query(alias="from")] = None) -> dict:
        """What the CIC and the car have told each other. Without `from`, only the number of the next message."""
        messages, offset = fleet.get(name).traffic(start)
        return {"messages": [m._asdict() for m in messages], "offset": offset}

    # ---- USB

    @app.post("/api/vms/{name}/usb", tags=["usb"])
    def plug(name: str, body: Stick, agent: Agent = "") -> dict:
        """Plug a disk image or a folder, and wait until the CIC has mounted it."""
        vm = fleet.get(name)
        offset = vm.console.size() if vm.alive else 0
        with do(name, agent, f"usb plug {shlex.quote(body.path)}" + " --usb0" * body.usb0):
            mount = vm.plug(Path(body.path), body.usb0)
        return {"mount": mount, "offset": offset}

    @app.delete("/api/vms/{name}/usb", tags=["usb"])
    def unplug(name: str, agent: Agent = "") -> dict:
        with do(name, agent, "usb unplug"):
            fleet.get(name).unplug()
        return {}

    @app.get("/api/vms/{name}/usb/files", tags=["usb"])
    def stick_files(name: str) -> list[dict]:
        """Files of the last stick, once unplugged."""
        with fleet.get(name).stick_image() as image:
            return [{"path": e.path, "size": e.size, "folder": e.is_dir} for e in image.entries()]

    @app.get("/api/vms/{name}/usb/files/{path:path}", tags=["usb"])
    def stick_file(name: str, path: str) -> Response:
        with fleet.get(name).stick_image() as image:
            return Response(image.read(path), media_type="application/octet-stream")

    # ---- network

    @app.post("/api/vms/{name}/network", tags=["network"])
    def connect(name: str, body: Network, agent: Agent = "") -> dict:
        """Plug a USB Ethernet adapter on a private network, without access to this computer or the internet."""
        with do(name, agent, "net plug" + "".join(f" -p {host}:{guest}" for host, guest in body.ports)):
            return fleet.get(name).connect(body.ports)

    @app.delete("/api/vms/{name}/network", tags=["network"])
    def disconnect(name: str, agent: Agent = "") -> dict:
        with do(name, agent, "net unplug"):
            fleet.get(name).disconnect()
        return {}

    # ---- phone

    @app.post("/api/vms/{name}/phone", tags=["phone"])
    def plug_phone(name: str, body: PhoneApplication, agent: Agent = "") -> dict:
        """Plug an Android phone with the accessory mode. A TCP server plays its application."""
        with do(name, agent, f"phone plug --to {body.host}:{body.port}"):
            return fleet.get(name).plug_phone((body.host, body.port))

    @app.delete("/api/vms/{name}/phone", tags=["phone"])
    def unplug_phone(name: str, agent: Agent = "") -> dict:
        with do(name, agent, "phone unplug"):
            fleet.get(name).unplug_phone()
        return {}

    # ---- snapshots

    @app.get("/api/vms/{name}/snapshots", tags=["snapshots"])
    def snapshots(name: str) -> dict:
        return fleet.get(name, create=True).snapshots()

    @app.get("/api/vms/{name}/snapshots/{snapshot}/verify", tags=["snapshots"])
    def verify_snapshot(name: str, snapshot: str) -> dict:
        """Check both files. Older snapshots have no checksum and get a layout check only."""
        return fleet.get(name, create=True).verify_snapshot(snapshot)

    @app.post("/api/vms/{name}/snapshots", tags=["snapshots"])
    def save(name: str, body: SnapshotName, agent: Agent = "") -> dict:
        with do(name, agent, f"snap save {body.name}"):
            fleet.get(name).save(body.name)
        return {}

    @app.post("/api/vms/{name}/snapshots/{snapshot}/restore", tags=["snapshots"])
    def restore(name: str, snapshot: str, agent: Agent = "") -> dict:
        with do(name, agent, f"snap load {snapshot}") as event:
            fleet.get(name).restore(snapshot)
        return {"ms": event["ms"]}

    @app.delete("/api/vms/{name}/snapshots/{snapshot}", tags=["snapshots"])
    def delete_snapshot(name: str, snapshot: str, agent: Agent = "") -> dict:
        with do(name, agent, f"snap rm {snapshot}"):
            fleet.get(name, create=True).delete_snapshot(snapshot)
        return {}

    # ---- EEPROM and engine

    @app.get("/api/vms/{name}/eeprom", tags=["eeprom"])
    def eeprom_read(name: str, address: int, length: int) -> dict:
        return {"address": address, "data": fleet.get(name).eeprom_read(address, length).hex()}

    @app.put("/api/vms/{name}/eeprom", tags=["eeprom"])
    def eeprom_write(name: str, body: EepromData, agent: Agent = "") -> dict:
        try:
            data = bytes.fromhex(body.data)
        except ValueError as e:
            raise VMError("the data must be hexadecimal") from e
        with do(name, agent, f"eeprom write {body.address:#x} {body.data[:64]}{'...' * (len(body.data) > 64)}"):
            fleet.get(name).eeprom_write(body.address, data)
        return {}

    @app.put("/api/vms/{name}/eeprom/faults", tags=["eeprom"])
    def eeprom_faults(name: str, body: Faults, agent: Agent = "") -> dict:
        """Arm faults for the guest's next writes, and restart the trace."""
        with do(name, agent, f"eeprom arm {shlex.quote(body.directives)}"):
            fleet.get(name).eeprom_faults(body.directives)
        return {}

    @app.get("/api/vms/{name}/eeprom/trace", tags=["eeprom"])
    def eeprom_trace(name: str) -> list[str]:
        return fleet.get(name).eeprom_trace()

    @app.put("/api/vms/{name}/warp", tags=["engine"])
    def warp(name: str, body: Warp, agent: Agent = "") -> dict:
        with do(name, agent, f"warp {'on' if body.on else 'off'}"):
            fleet.get(name).set_warp(body.on)
        return {}

    @app.get("/api/vms/{name}/stats", tags=["engine"])
    def stats(name: str) -> dict:
        return fleet.get(name).counters()

    # ---- live view

    @app.websocket("/api/stream")
    async def stream(socket: WebSocket, vm: str = "default", compact: bool = False):
        """Binary JPEG frames and JSON status and log updates. Compact mode omits unchanged activity."""
        if not request_allowed(socket.headers):
            await socket.close(1008)
            return
        await socket.accept()
        with contextlib.suppress(WebSocketDisconnect, RuntimeError):
            await _stream(socket, fleet, vm, compact=compact)

    @app.websocket("/api/video")
    async def watch(socket: WebSocket, vm: str = "default"):
        """One binary message for each H.264 NAL unit. Closed when the CIC stops playing."""
        if not request_allowed(socket.headers):
            await socket.close(1008)
            return
        await socket.accept()
        with contextlib.suppress(UnknownVM, VMError, WebSocketDisconnect, RuntimeError):
            await _watch(socket, fleet.get(vm))

    @app.get("/", include_in_schema=False)
    def page() -> FileResponse:
        return FileResponse(PACKAGE / "web" / "index.html")

    app.mount("/web", StaticFiles(directory=PACKAGE / "web"), name="web")
    return app


async def _watch(socket: WebSocket, vm: VM) -> None:
    viewer = vm.watch_video()
    goodbye = asyncio.create_task(socket.receive())
    try:
        while not viewer.closed and not goodbye.done():
            unit = await asyncio.to_thread(viewer.next, STATUS_INTERVAL)
            if unit:
                await socket.send_bytes(unit)
        if not goodbye.done():
            await socket.close()
    finally:
        goodbye.cancel()
        viewer.close()


async def _stream(socket: WebSocket, fleet: Fleet, name: str, *, compact: bool = False) -> None:
    clock = asyncio.get_running_loop().time
    launch, frame, offset = None, -1, 0
    next_status, revision, last_events = 0.0, -1, None
    while True:
        try:
            vm = fleet.get(name)
        except UnknownVM:
            vm, launch = None, None
        if vm and vm.alive:
            if vm.run_id != launch:
                launch, frame = vm.run_id, -1
                next_status = 0.0
                offset = max(0, vm.console.size() - LOG_BACKLOG)
                await socket.send_json({"type": "log", "reset": True, "text": "", "run_id": launch})
            frame, picture = await asyncio.to_thread(vm.display.next_jpeg, frame)
            if vm.run_id != launch or not vm.alive:
                continue
            if picture:
                await socket.send_bytes(picture)
            text, offset = vm.console.read(offset)
            if text:
                await socket.send_json({"type": "log", "text": text})
        events = last_events
        if revision != fleet.activity_revision:
            revision = fleet.activity_revision
            events = fleet.activity(name, limit=100)
        if events != last_events or clock() >= next_status:
            message = {"type": "status", "vms": [v.status() for v in fleet.list()]}
            if not compact or events != last_events:
                message["activity"] = events
            last_events, next_status = events, clock() + STATUS_INTERVAL
            await socket.send_json(message)
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(FRAME_INTERVAL):
                await socket.receive()
                return  # The page never talks here: this is its goodbye.
