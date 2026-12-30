"""The `cicvm` command."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Iterable, Iterator
from http.client import HTTPException
from pathlib import Path
from typing import TextIO

from . import __version__
from .car import DEVICES, GET, KEYS, KNOB, MAX_DATA, ROTATION, SET, STATUS
from .client import DEFAULT_PORT, ApiError, Client
from .limits import (
    FAULT_BYTES,
    FAULTS,
    MAX_AGENT,
    MAX_HOLD,
    MAX_TURN,
    MAX_VOLUME,
    MAX_WAIT,
    READY_SNAPSHOT,
    TRIP_LIMITS,
    valid_snapshot,
)
from .paths import VM_NAME, Paths, SetupError
from .phone import ANDROID_AUTO
from .storage import EEPROM_SIZE
from .trace import PORT, Status, listen, statuses

FAILED, NO_MATCH = 125, 1      # like docker: apart from what the guest's commands return
FOLLOW_INTERVAL = 0.2
OPERATIONS = {SET: "set", GET: "get", STATUS: "status"}
TRIP = {"speed": "km/h", "range": "km", "consumption": "l/100 km", "average_speed": "km/h"}


def emit(args, value, text: str | None = None) -> None:
    if args.json:
        print(json.dumps(value), flush=True)
    elif text:
        print(text, flush=True)


def table(rows: list[tuple], head: tuple) -> str:
    rows = [head, *[tuple(map(str, row)) for row in rows]]
    widths = [max(map(len, column)) for column in zip(*rows)]
    return "\n".join("  ".join(cell.ljust(w) for cell, w in zip(row, widths)).rstrip() for row in rows)


def integer(text: str) -> int:
    return int(text, 0)


def duration(text: str) -> float:
    value = float(text)
    if not 0 <= value <= threading.TIMEOUT_MAX:
        raise ValueError("not a duration")
    return value


def bounded(low: int, high: int, *, whole: bool = False, positive: bool = False):
    """Parse a numeric argument with the same limits as the HTTP API."""
    def parse(text: str) -> int | float:
        try:
            value = int(text) if whole else float(text)
            if low <= value <= high and (not positive or value > 0):
                return value
        except ValueError:
            pass
        kind = "an integer" if whole else "a number"
        limits = f"above 0 and at most {high}" if positive else f"from {low} to {high}"
        raise argparse.ArgumentTypeError(f"expected {kind} {limits}")

    return parse


timeout = bounded(0, MAX_WAIT, positive=True)
port_number = bounded(1, 65535, whole=True)


def size_mb(files: list[Path]) -> int:
    return sum(f.stat().st_size for f in files) >> 20


# ---- service

def doctor(vm: Client, args) -> int:
    from .setup import changed_files

    if args.offline:
        paths = Paths.locate()
        health = paths.report()
    else:
        health = vm.health()
        paths = Paths(Path(health["home"]), Path(health["engine"]), Path(health["firmware"]))
    lines = [f"{key:9} {health[key]}" for key in ("version", "engine", "firmware", "home")]
    if health["version"] != __version__:
        health["problems"].append(
            f"service version {health['version']} differs from client {__version__}. Run cicvm quit, then cicvm setup")
    elif paths.managed_engine and paths.engine.is_file():
        changed = changed_files(paths.engine.parent)
        health["engine_changes"] = changed
        if changed:
            health["problems"].append(f"engine files missing or changed: {', '.join(changed)}. Run cicvm setup")
        else:
            lines.append("verified  engine files")
    lines += [f"problem   {problem}" for problem in health["problems"]] or ["ready"]
    if not health["problems"] and (old := size_mb(paths.stale_snapshots())):
        lines.append(f"{old} MB of snapshots belong to another engine, firmware or car: cicvm snap prune removes them")
    emit(args, health, "\n".join(lines))
    return FAILED if health["problems"] else 0


def setup(args) -> int:
    from .setup import install_engine, install_firmware, reuse_engine

    paths = Paths.locate()
    if args.engine_zip:
        install_engine(paths, Path(args.engine_zip))
    elif paths.managed_engine and not reuse_engine(paths):
        if args.offline:
            raise SetupError("the installed engine is missing or different. Supply the release ZIP with --engine-zip")
        if not args.json:
            print("downloading the engine", flush=True)
        install_engine(paths)
    if args.firmware:
        install_firmware(paths, Path(args.firmware))
    problems = paths.problems()
    emit(args, {"ready": not problems, "problems": problems}, "\n".join(problems) or "ready")
    return FAILED if problems else 0


def test(vm: Client, args) -> int:
    def report(step: str, passed: bool, seconds: float, text: str) -> None:
        emit(args, {"step": step, "passed": passed, "seconds": round(seconds, 1), "text": text},
             f"{'ok' if passed else 'FAILED':6}  {step:8} {seconds:6.1f} s  {text}")

    from .acceptance import Acceptance  # slow to load, and no other command needs it
    return 0 if Acceptance(vm, report).run(reboot=not args.quick) else FAILED


def _service_pid() -> int:
    """On Windows the venv launcher can hold service.log beyond the interpreter's exit."""
    pid = os.getpid()
    starter = os.environ.pop("CICVM_STARTED_BY", "")
    if os.name == "nt" and starter and str(parent := os.getppid()) != starter:
        import psutil

        with contextlib.suppress(psutil.Error, OSError):
            launcher = psutil.Process(parent)
            if str(launcher.ppid()) == starter and Path(launcher.exe()) == Path(sys.executable):
                return parent
    return pid


def serve(args) -> int:
    import uvicorn

    from .server import create_app

    pid = _service_pid()

    def on_quit() -> int:
        server.should_exit = True
        return pid

    config = uvicorn.Config(create_app(on_quit=on_quit), host="127.0.0.1", port=args.port,
                            log_level="warning", timeout_graceful_shutdown=2)
    server = uvicorn.Server(config)
    print(f"http://127.0.0.1:{args.port}", flush=True)
    server.run()
    return 0


def ui(vm: Client, args) -> None:
    url = f"{vm.url}/?vm={vm.vm}"
    places = (os.environ.get(k) for k in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"))
    browsers = [Path(p) / tail for p in places if p for tail in
                (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe")]
    browser = next((str(b) for b in browsers if b.is_file()), None) \
        or shutil.which("chromium") or shutil.which("google-chrome")
    if browser and not args.tab:
        subprocess.Popen([browser, f"--app={url}", "--window-size=1440,920"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        import webbrowser
        webbrowser.open(url)
    emit(args, {"url": url}, url)


def quit_service(vm: Client, args) -> None:
    if vm.running():
        vm.quit()


def activity(vm: Client, args) -> None:
    events = vm.activity(args.all)
    rows = [(time.strftime("%H:%M:%S", time.localtime(e["time"])), e["agent"] or "-", e["state"],
             f"{e['ms']} ms" if e["ms"] is not None else "", e["command"]) for e in events]
    emit(args, events, table(rows, ("TIME", "AGENT", "STATE", "TOOK", "COMMAND")))


# ---- power

def up(vm: Client, args) -> None:
    status = next((s for s in vm.list() if s["name"] == vm.vm), None)
    if status and status["state"] == "ready":
        if args.snapshot is not None:
            raise ValueError(f"{vm.vm} is already running. Use snap load {args.snapshot} to replace its state")
        if status["paused"]:
            vm.resume()
            return emit(args, vm.status(), f"{vm.vm} is running again")
        return emit(args, status, f"{vm.vm} is already running")
    start = time.monotonic()
    result = vm.start(snapshot=args.snapshot) if args.snapshot is not None else vm.start(args.cold)
    emit(args, result, f"{vm.vm} is ready ({time.monotonic() - start:.1f} s)")


def down(vm: Client, args) -> None:
    vm.stop()


def pause(vm: Client, args) -> None:
    vm.pause()


def resume(vm: Client, args) -> None:
    vm.resume()


def reboot(vm: Client, args) -> None:
    emit(args, vm.reboot())


def ls(vm: Client, args) -> None:
    vms = vm.list()
    rows = [(s["name"], "paused" if s["paused"] else s["state"], s.get("cores", ""), s.get("memory", ""),
             (s["usb"] or {}).get("mount", ""), s["task"] or s["error"]) for s in vms]
    emit(args, vms, table(rows, ("NAME", "STATE", "CORES", "MB", "USB", "DOING")))


# ---- guest

def sh(vm: Client, args) -> int:
    command = " ".join(args.command) if args.command else sys.stdin.read().strip()
    output, status = vm.run(command, args.timeout)
    emit(args, {"output": output, "status": status}, output.removesuffix("\n"))
    return status


def list_changes(found: dict[str, list]) -> str:
    lines = [f"{sign} {path}" for kind, sign in (("added", "+"), ("changed", "~"), ("removed", "-"))
             for path in found[kind]]
    lines += [f"~ eeprom 0x{first:04x}-0x{last:04x}" for first, last in found["eeprom"]]
    return "\n".join(lines) or "no change"


def changes(vm: Client, args) -> None:
    found = vm.changes()
    emit(args, found, list_changes(found))


def install(vm: Client, args) -> int:
    """Everything a person does to try an installer: plug the stick, run it, unplug it, see what it changed."""
    if not (Path(args.folder) / args.script).is_file():
        raise ValueError(f"no {args.script} in {args.folder}")
    mount = vm.plug(args.folder, usb0=True)["mount"]
    try:
        output, status = vm.run(f"ksh {shlex.quote(f'{mount}/{args.script}')} /fs/usb0", args.timeout)
    finally:
        vm.unplug()
    found = vm.changes()
    emit(args, {"status": status, "output": output, "changes": found},
         "\n".join(filter(None, (output.rstrip("\n"), list_changes(found)))))
    return status


def console(vm: Client, args) -> None:
    print(f"Root shell of {vm.vm}. Ctrl+Z then Enter, or 'exit', to leave." if os.name == "nt"
          else f"Root shell of {vm.vm}. Ctrl+D or 'exit' to leave.")
    while True:
        try:
            command = input("# ").strip()
        except (EOFError, KeyboardInterrupt):
            return print()
        if command == "exit":
            return None
        if not command:
            continue
        try:
            output, status = vm.run(command, args.timeout)
        except ApiError as e:
            print(e.output + f"cicvm: {e}", file=sys.stderr)
            continue
        print(output, end="" if output.endswith("\n") or not output else "\n")
        if status:
            print(f"[{status}]")


def push(vm: Client, args) -> None:
    vm.push(args.source, args.target)


def pull(vm: Client, args) -> None:
    path = str(vm.pull(args.source, args.target))
    emit(args, {"path": path}, path)


def log(vm: Client, args) -> None:
    wanted = re.compile(args.grep or "")
    text, offset = vm.log(args.start)
    while True:
        chunk, offset = vm.log(offset)
        if not chunk:
            break
        text += chunk
    rest = ""
    if args.follow:             # the end of the last line is still to come
        text, _, rest = text.rpartition("\n")
    lines = [line for line in text.splitlines() if wanted.search(line)][-args.lines:]
    emit(args, {"lines": lines, "offset": offset}, "\n".join(lines))
    while args.follow:
        time.sleep(FOLLOW_INTERVAL)
        text, offset = vm.log(offset)
        *whole, rest = (rest + text).split("\n")
        for line in whole:
            if wanted.search(line):
                emit(args, {"lines": [line], "offset": offset}, line)


def wait(vm: Client, args) -> int:
    line, offset = vm.wait(args.pattern, args.start, args.timeout)
    emit(args, {"line": line, "offset": offset}, line)
    args.start = offset         # for the next one in a script
    return NO_MATCH if line is None else 0


def validate(step) -> None:
    """Catch bad arguments before any script step gets a chance to change the VM."""
    if not VM_NAME.fullmatch(step.vm):
        raise ValueError(f"invalid VM name {step.vm!r}")
    if len(step.agent) > MAX_AGENT or not step.agent.isprintable() or any(ord(c) > 255 for c in step.agent):
        raise ValueError(f"agent names must contain at most {MAX_AGENT} printable Latin-1 characters")
    if step.action is wait:
        re.compile(step.pattern)
    if step.action is log and step.grep:
        re.compile(step.grep)
    if step.action is most and sum(map(len, step.data)) > MAX_DATA:
        raise ValueError(f"a message holds at most {MAX_DATA} bytes")
    if step.action in (eeprom_read, eeprom_write):
        length = step.length if step.action is eeprom_read else len(bytes.fromhex(step.data))
        if not (0 <= step.address and 0 < length and step.address + length <= EEPROM_SIZE):
            raise ValueError(f"outside the {EEPROM_SIZE}-byte EEPROM")
    if step.action is eeprom_arm:
        faults = "; ".join(step.faults)
        if not FAULTS.fullmatch(faults) or len(" ".join(faults.split()).encode()) > FAULT_BYTES:
            raise ValueError("invalid EEPROM fault list")
    if getattr(step, "snapshot", None) is not None:
        if not valid_snapshot(step.snapshot):
            raise ValueError(f"not a valid snapshot name: {step.snapshot}")
        if step.action is snap_save and step.snapshot.lower() == READY_SNAPSHOT:
            raise ValueError(f"{step.snapshot} is the state every VM starts from: choose another name")


def parse_script(vm: Client, args) -> list[tuple[int, str, float | argparse.Namespace]]:
    """Parse every command before contacting the service or acting on a VM."""
    steps = []
    commands = parser()
    commands.set_defaults(vm=vm.vm, agent=vm.agent, json=args.json)
    if args.file == "-":
        stream = getattr(sys.stdin, "buffer", None)
        source = stream.read().decode("utf-8-sig") if stream else sys.stdin.read().removeprefix("\ufeff")
    else:
        source = Path(args.file).read_text("utf-8-sig")
    for number, text in enumerate(source.splitlines(), 1):
        try:
            words = shlex.split(text, comments=True)
            if words[:1] == ["sleep"]:
                if len(words) != 2:
                    raise ValueError("sleep takes one duration")
                steps.append((number, text, duration(words[1])))
            elif words:
                # Help and version output inside a script are diagnostics, never JSON results.
                with contextlib.redirect_stdout(sys.stderr):
                    step = commands.parse_args(words)
                if step.action in (serve, setup, play):
                    raise ValueError(f"{words[0]} cannot be part of a script")
                if args.file == "-" and step.action is sh and not step.command:
                    raise ValueError("sh needs a command when the script is read from standard input")
                validate(step)
                steps.append((number, text, step))
        except (ValueError, IndexError, SystemExit, re.error) as e:
            reason = "" if isinstance(e, SystemExit) else f" ({e})"     # argparse has printed it
            raise ValueError(f"{args.file}:{number}: {text.strip()}{reason}") from None
    return steps


def play(vm: Client, args) -> int:
    """Run a script whose lines are cicvm commands, until one fails."""
    steps = parse_script(vm, args)
    commands = [s for _, _, s in steps if not isinstance(s, float)]
    if args.check:
        if args.on_failure:
            raise ValueError("--on-failure cannot be used with --check")
        names = list(dict.fromkeys(s.vm for s in commands))
        emit(args, {"steps": len(steps), "vms": names}, f"{len(steps)} steps checked")
        return 0
    with open(args.report, "x", encoding="utf-8") if args.report else contextlib.nullcontext() as report:
        return run_script(vm, args, steps, commands, report)


def run_script(vm: Client, args, steps, commands, report: TextIO | None) -> int:
    if any(needs_service(s) for s in commands):
        vm.ensure_service()
    # Capture each cursor before any step can produce output, even on a different VM.
    offsets = {}
    for s in commands:
        if s.action is not wait or s.start is not None or s.vm in offsets:
            continue
        try:
            offsets[s.vm] = Client(s.vm, s.agent, vm.port).status().get("log", 0)
        except ApiError as e:
            if e.status != 404:       # the script may start the VM itself
                raise
            offsets[s.vm] = 0
    for number, text, step in steps:
        if not args.json:
            print(f"> {text.strip()}", flush=True)
        start, status = time.monotonic(), FAILED
        delay = isinstance(step, float)
        target = None
        try:
            if delay:
                time.sleep(step)
                status = 0
                continue
            target = Client(step.vm, step.agent, vm.port)
            if step.action is wait and step.start is None:
                step.start = offsets[step.vm]
            status = step.action(target, step) or 0
        except (ApiError, OSError, HTTPException, ValueError, SetupError, re.error):
            print(f"{args.file}:{number}: {'sleep' if delay else step.vm} failed", file=sys.stderr)
            raise
        finally:
            if report:
                row = {"line": number, "command": "sleep" if delay else step.verb,
                       "vm": None if delay else step.vm, "agent": None if delay else step.agent,
                       "ms": round(1000 * (time.monotonic() - start)), "status": status}
                print(json.dumps(row), file=report, flush=True)
            if status and target is not None and args.on_failure:
                try:
                    folder = target.capture(args.on_failure, f"line {number} {step.verb} (status {status})")
                    print(f"cicvm: failure files in {folder}", file=sys.stderr)
                except Exception as e:  # diagnostics must not hide a guest failure
                    print(f"cicvm: could not save failure files: {e}", file=sys.stderr)
        if status:
            print(f"{args.file}:{number}: {step.vm} exited with status {status}", file=sys.stderr)
            return status
        if step.action is wait:
            offsets[step.vm] = step.start
        elif step.action in (down, reboot):
            offsets[step.vm] = 0
    return 0


def rectangle(text: str) -> tuple[int, int, int, int]:
    x, y, width, height = map(int, text.split(","))
    if min(x, y) < 0 or min(width, height) < 1:
        raise ValueError
    return x, y, x + width, y + height


def expect(vm: Client, args) -> int:
    """Wait until the display looks like a picture."""
    from io import BytesIO

    from PIL import Image, ImageChops

    def load(source) -> Image.Image:
        with Image.open(source) as image:
            if args.region and (args.region[2] > image.width or args.region[3] > image.height):
                raise ValueError(f"region extends outside the {image.width}x{image.height} picture")
            rgb = image.convert("RGB")
            return rgb.crop(args.region) if args.region else rgb

    wanted = load(args.file)
    deadline = time.monotonic() + args.timeout
    etag = None
    found = False
    while True:
        picture, etag = vm.screenshot_if_changed(etag)
        if picture is not None:
            shown = load(BytesIO(picture))
            if shown.size != wanted.size:
                raise ValueError(f"{args.file} has not the size of the display")
            difference = max(high for _, high in ImageChops.difference(shown, wanted).getextrema())
            found = difference <= args.tolerance
        if found or time.monotonic() > deadline:
            break
        time.sleep(FOLLOW_INTERVAL)
    emit(args, {"found": found, "difference": difference}, None if found else f"largest difference: {difference}")
    return 0 if found else NO_MATCH


def shot(vm: Client, args) -> None:
    Path(args.file).write_bytes(vm.screenshot())
    emit(args, {"file": str(Path(args.file).resolve())}, args.file)


def capture(vm: Client, args) -> int:
    folder = vm.capture(args.directory)
    errors = json.loads((folder / "status.json").read_text("utf-8"))["errors"]
    lines = [str(folder), *(f"{source}: {reason}" for source, reason in errors.items())]
    emit(args, {"directory": str(folder), "errors": errors}, "\n".join(lines))
    return FAILED if errors else 0


def video(vm: Client, args) -> None:
    pieces = vm.video(args.timeout)
    first = next(pieces, b"")           # without a picture, an older file stays
    if not first:
        raise ValueError("the video ended before the first picture")
    size = len(first)
    with open(args.file, "wb") as file, contextlib.suppress(KeyboardInterrupt):
        file.write(first)
        for data in pieces:
            size += file.write(data)
    emit(args, {"file": str(Path(args.file).resolve()), "size": size}, args.file)


def key(vm: Client, args) -> None:
    for name in args.keys:
        vm.press(name, args.hold)


def turn(vm: Client, args) -> None:
    vm.turn(args.steps)


def volume(vm: Client, args) -> None:
    vm.volume(args.steps)


def car(vm: Client, args) -> None:
    values = {name: getattr(args, name) for name in TRIP if getattr(args, name) is not None}
    trip = vm.drive(**values)
    emit(args, trip, "\n".join(f"{name.replace('_', ' '):14} {trip[name]:g} {unit}" for name, unit in TRIP.items()))


def imitate(vm: Client, messages: Iterable[Status], command: str) -> int:
    """Send the messages of another car in the name of this one. Returns how many."""
    count, position = 0, None
    for message in messages:
        if message.block not in DEVICES:
            continue
        count += 1
        if (message.block, message.function) == (KNOB, ROTATION):       # tells where the knob is, not how far it went
            if len(message.data) < 5:
                continue
            before, position = position, int.from_bytes(message.data[3:5], "big")
            if before is not None and (steps := (position - before + 0x8000) % 0x10000 - 0x8000):
                vm.turn(max(-MAX_TURN, min(steps, MAX_TURN)), command)
        else:
            vm.most(*message.block, message.function, message.data, command)
    return count


def in_time(messages: Iterable[Status]) -> Iterator[Status]:
    start, last = 0.0, float("inf")
    for message in messages:
        if message.time < last:         # the first one, or the CIC started again
            start = time.monotonic() - message.time if message.time + 1 < last else start
        last = message.time
        time.sleep(max(0, start + message.time - time.monotonic()))
        yield message


def replay(vm: Client, args) -> None:
    with open(args.file, encoding="latin-1") as lines:
        if not (count := imitate(vm, in_time(statuses(lines)), f"replay {args.file}")):
            raise ValueError(f"no message of the car in {args.file}")
    emit(args, {"messages": count}, f"{count} messages")


def mirror(vm: Client, args) -> None:
    print(f"following {args.host}, Ctrl+C to stop", file=sys.stderr)
    imitate(vm, statuses(listen(args.host, args.port)), f"mirror {args.host}")
    raise OSError(f"{args.host} closed the connection")


def record(vm: Client, args) -> None:
    print(f"recording {args.host}, Ctrl+C to stop", file=sys.stderr)
    try:
        with open(args.file, "x", encoding="latin-1", newline="\n", buffering=1) as file:
            for line in listen(args.host, args.port):
                if args.all or any(s.block in DEVICES for s in statuses([line])):
                    file.write(line.strip("\r") + "\n")
    except ConnectionError:
        if not Path(args.file).stat().st_size:
            Path(args.file).unlink()
        raise
    raise OSError(f"{args.host} closed the connection")


def tolerance(text: str) -> int:
    if not 0 <= int(text) <= 255:
        raise ValueError
    return int(text)


def most_source(text: str) -> tuple[int, int]:
    block, instance = (int(part, 16) for part in text.split(":"))
    if not (0 <= block <= 0xFF and 0 <= instance <= 0xFF):
        raise ValueError
    return block, instance


def most_function(text: str) -> int:
    function = int(text, 16)
    if not 0 <= function <= 0xFFF:
        raise ValueError
    return function


def most(vm: Client, args) -> None:
    vm.most(*args.source, args.function, b"".join(args.data))


def listen_most(vm: Client, args) -> None:
    offset = vm.traffic()[1]
    while True:
        messages, offset = vm.traffic(offset)
        for m in messages:
            if args.device in (None, (m["block"], m["instance"])):
                at = time.strftime("%H:%M:%S", time.localtime(m["time"])) + f"{m['time'] % 1:.3f}"[1:]
                operation = OPERATIONS.get(m["operation"], f"{m['operation']:X}")
                emit(args, m, f"{at} {'->' if m['to_cic'] else '<-'} CIC  {m['block']:02X}:{m['instance']:02X} "
                              f"{m['function']:03X} {operation:6} {bytes.fromhex(m['data']).hex(' ')}".rstrip())
        time.sleep(FOLLOW_INTERVAL)


# ---- USB

def forward(text: str) -> tuple[int, int]:
    host, _, guest = text.rpartition(":")
    ports = int(host or 0), int(guest)
    if not (0 <= ports[0] < 65536 and 0 < ports[1] < 65536):
        raise ValueError
    return ports


def show_network(args, network: dict | None) -> None:
    lines = [f"{network['interface']} {network['address']}"] if network else ["unplugged"]
    lines += [f"127.0.0.1:{host} -> {guest}" for guest, host in (network or {}).get("ports", {}).items()]
    emit(args, network, "\n".join(lines))


def net_plug(vm: Client, args) -> None:
    show_network(args, vm.connect(args.ports))


def net_show(vm: Client, args) -> None:
    show_network(args, vm.status()["network"])


def net_unplug(vm: Client, args) -> None:
    vm.disconnect()


def address(text: str) -> tuple[str, int]:
    host, _, port = text.rpartition(":")
    if not 0 < int(port) < 65536:
        raise ValueError
    return host or ANDROID_AUTO[0], int(port)


def show_phone(args, phone: dict | None) -> None:
    text = "unplugged"
    if phone:
        text = f"{phone['to']} {'connected' if phone['connected'] else 'waiting for the CIC'}"
    emit(args, phone, "\n".join(filter(None, (text, phone and phone["error"]))))


def phone_plug(vm: Client, args) -> None:
    show_phone(args, vm.plug_phone(args.to))


def phone_show(vm: Client, args) -> None:
    show_phone(args, vm.status()["phone"])


def phone_unplug(vm: Client, args) -> None:
    vm.unplug_phone()


def usb_plug(vm: Client, args) -> None:
    reply = vm.plug(args.path, args.usb0)
    emit(args, reply, reply["mount"])


def usb_unplug(vm: Client, args) -> None:
    vm.unplug()


def usb_ls(vm: Client, args) -> None:
    files = vm.stick_files()
    emit(args, files, "\n".join(f"{f['size']:>10}  {f['path']}" + "/" * f["folder"] for f in files))


def usb_get(vm: Client, args) -> None:
    data = vm.stick_file(args.path)
    if args.output:
        Path(args.output).write_bytes(data)
    elif b"\0" in data and sys.stdout.isatty():
        raise ValueError(f"{args.path} is a binary file: add -o FILE")
    else:
        sys.stdout.buffer.write(data)


# ---- snapshots, EEPROM, engine

def snap_ls(vm: Client, args) -> None:
    found = vm.snapshots()
    rows = [(name, f"{s['size'] >> 20} MB", time.strftime("%Y-%m-%d %H:%M", time.localtime(s["created"])))
            for name, s in found.items()]
    emit(args, found, table(rows, ("NAME", "SIZE", "CREATED")))


def snap_save(vm: Client, args) -> None:
    vm.save(args.snapshot)


def snap_verify(vm: Client, args) -> int:
    results, lines = [], []
    failed = False
    for name in vm.snapshots() if args.all else [args.snapshot]:
        try:
            result = vm.verify_snapshot(name)
        except ApiError as e:
            if not args.all:
                raise
            results.append({"name": name, "error": str(e)})
            lines.append(f"{name} FAILED  {e}")
            failed = True
            continue
        results.append(result)
        check = "checksum verified" if result["sha256"] else "layout checked (older snapshot without a checksum)"
        recovery = " using backup metadata" if result["backup"] else ""
        lines.append(f"{name} {check}{recovery}")
    emit(args, results if args.all else results[0], "\n".join(lines) or "no snapshots")
    return FAILED if failed else 0


def snap_load(vm: Client, args) -> None:
    ms = vm.restore(args.snapshot)
    emit(args, {"ms": ms}, f"{args.snapshot} restored in {ms} ms")


def snap_rm(vm: Client, args) -> None:
    vm.delete_snapshot(args.snapshot)


def snap_prune(vm: Client, args) -> None:
    paths = Paths.locate()
    paths.check()
    old = paths.stale_snapshots()
    freed = size_mb(old)
    if args.dry_run:
        files = [str(file.relative_to(paths.home)) for file in sorted(old)]
        emit(args, {"files": files, "size_mb": freed}, "\n".join([*files, f"{freed} MB would be freed"]))
        return
    for file in old:
        file.unlink()
    for folder in {file.parent for file in old}:
        if not any(folder.iterdir()):
            folder.rmdir()
    emit(args, {"freed_mb": freed}, f"{freed} MB freed")


def eeprom_read(vm: Client, args) -> None:
    data = vm.eeprom_read(args.address, args.length)
    lines = [f"{args.address + i:04x}  {data[i:i + 16].hex(' ')}" for i in range(0, len(data), 16)]
    emit(args, {"address": args.address, "data": data.hex()}, "\n".join(lines))


def eeprom_write(vm: Client, args) -> None:
    vm.eeprom_write(args.address, bytes.fromhex(args.data))


def eeprom_save(vm: Client, args) -> None:
    Path(args.file).write_bytes(vm.eeprom_read(0, EEPROM_SIZE))
    emit(args, {"file": str(Path(args.file).resolve())}, args.file)


def eeprom_load(vm: Client, args) -> None:
    data = Path(args.file).read_bytes()
    if len(data) != EEPROM_SIZE:
        raise ValueError(f"{args.file} holds {len(data)} bytes, not the {EEPROM_SIZE} of the EEPROM")
    vm.eeprom_write(0, data)


def eeprom_arm(vm: Client, args) -> None:
    vm.eeprom_faults("; ".join(args.faults))


def eeprom_trace(vm: Client, args) -> None:
    lines = vm.eeprom_trace()
    emit(args, lines, "\n".join(lines))


def warp(vm: Client, args) -> None:
    vm.set_warp(args.state == "on")


def stats(vm: Client, args) -> None:
    counters = vm.counters()
    emit(args, counters, "\n".join(f"{name:20} {value}" for name, value in counters.items()))


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="cicvm", description="Run and drive BMW CIC virtual machines.",
                                   epilog=f"Exit status: the guest command's own for 'sh', {NO_MATCH} when 'wait' or "
                                          f"'expect' finds nothing, {FAILED} when cicvm itself fails.")
    root.add_argument("-n", "--vm", default=os.environ.get("CICVM_VM", "default"), help="VM name [default]")
    root.add_argument("--agent", default=os.environ.get("CICVM_AGENT", ""),
                      help="name shown in the activity log [$CICVM_AGENT]")
    root.add_argument("--json", action="store_true", help="print JSON")
    root.add_argument("--version", action="version", version=f"cicvm {__version__}")
    commands = root.add_subparsers(metavar="COMMAND", required=True)

    def add(group, name: str, action, summary: str):
        sub = group.add_parser(name, help=summary, description=summary)
        sub.set_defaults(action=action, verb=sub.prog.removeprefix("cicvm "))
        return sub

    def nested(name: str, summary: str):
        return commands.add_parser(name, help=summary, description=summary) \
            .add_subparsers(metavar="COMMAND", required=True)

    c = add(commands, "up", up, "start a VM and wait until it is usable")
    boot = c.add_mutually_exclusive_group()
    boot.add_argument("--cold", action="store_true", help="boot instead of resuming the 'ready' snapshot")
    boot.add_argument("--snapshot", metavar="NAME", help="start a stopped VM directly from this snapshot")
    add(commands, "down", down, "stop a VM")
    add(commands, "pause", pause, "freeze a VM, which then uses no processor; any command resumes it")
    add(commands, "resume", resume, "let a paused VM run again")
    add(commands, "reboot", reboot, "cut the power and boot again, keeping the flash, disk and EEPROM")
    add(commands, "ls", ls, "list the VMs")

    c = add(commands, "sh", sh, "run a command in the guest's root shell")
    c.add_argument("-t", "--timeout", type=timeout, default=60, metavar="S")
    c.add_argument("command", nargs=argparse.REMAINDER, help="read from standard input when absent")
    c = add(commands, "console", console, "open the guest's root shell")
    c.add_argument("-t", "--timeout", type=timeout, default=60, metavar="S", help="limit for each command")
    c = add(commands, "push", push, "copy a file or a folder into the CIC")
    c.add_argument("source")
    c.add_argument("target", help="path in the CIC")
    c = add(commands, "pull", pull, "copy a file or a folder out of the CIC")
    c.add_argument("source", help="path in the CIC")
    c.add_argument("target", nargs="?", default=".")
    c = add(commands, "install", install, "plug a folder as a stick, run its installer, unplug it, list what changed")
    c.add_argument("folder")
    c.add_argument("script", nargs="?", default="install.sh", help="in this folder [install.sh]")
    c.add_argument("-t", "--timeout", type=timeout, default=600, metavar="S")
    add(commands, "changes", changes, "list what changed in the flash, disk and EEPROM since the last snapshot")
    c = add(commands, "log", log, "print the system log")
    c.add_argument("-f", "--follow", action="store_true")
    c.add_argument("-g", "--grep", metavar="REGEX")
    c.add_argument("-l", "--lines", type=int, default=0, metavar="N", help="only the last N lines")
    c.add_argument("--from", dest="start", type=int, default=0, metavar="OFFSET")
    c = add(commands, "wait", wait, "wait for a log line")
    c.add_argument("pattern", metavar="REGEX")
    c.add_argument("--from", dest="start", type=int, metavar="OFFSET", help="also search from here [now]")
    c.add_argument("-t", "--timeout", type=timeout, default=60, metavar="S")

    c = add(commands, "shot", shot, "save the display as PNG")
    c.add_argument("file", nargs="?", default="screen.png")
    add(commands, "capture", capture, "save the screen, log tail and status together in a new subfolder") \
        .add_argument("directory", metavar="DIR")
    c = add(commands, "expect", expect, "wait until the display looks like a picture saved by 'shot'")
    c.add_argument("file")
    c.add_argument("--region", type=rectangle, metavar="X,Y,W,H", help="compare only this part")
    c.add_argument("--tolerance", type=tolerance, default=0, metavar="N",
                   help="accepted difference of colour, 0 to 255")
    c.add_argument("-t", "--timeout", type=duration, default=10, metavar="S")
    c = add(commands, "play", play, "run a script whose lines are cicvm commands, until one fails")
    c.add_argument("file", help="UTF-8 script, or - for standard input")
    mode = c.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="check the script syntax without running it")
    mode.add_argument("--report", metavar="FILE", help="write each step's duration and exit status to a new JSONL file")
    c.add_argument("--on-failure", metavar="DIR", help="save the failed VM's screen, log tail and status here")
    c = add(commands, "video", video, "record what the CIC sends to its video decoder, until it stops or Ctrl+C")
    c.add_argument("file", nargs="?", default="video.h264")
    c.add_argument("-t", "--timeout", type=timeout, default=60, metavar="S", help="how long to wait for a picture")
    c = add(commands, "key", key, "press iDrive keys")
    c.add_argument("keys", nargs="+", choices=KEYS, metavar="KEY", help=", ".join(KEYS))
    c.add_argument("--hold", type=bounded(0, MAX_HOLD, positive=True), default=0.1, metavar="S")
    c = add(commands, "turn", turn, "turn the iDrive knob")
    c.add_argument("steps", type=bounded(-MAX_TURN, MAX_TURN, whole=True), help="positive is clockwise")
    c = add(commands, "volume", volume, "turn the volume knob")
    c.add_argument("steps", type=bounded(-MAX_VOLUME, MAX_VOLUME, whole=True), help="positive is louder")
    c = add(commands, "car", car, "change what the car tells about its trip, print all of it")
    for name, unit in TRIP.items():
        c.add_argument("--" + name.replace("_", "-"), type=bounded(0, TRIP_LIMITS[name]), metavar="N", help=unit)
    c = add(commands, "replay", replay, "send what a real car told its CIC, from a recording")
    c.add_argument("file")
    c = add(commands, "record", record, "record a real car for replay. Only reads from it")
    c.add_argument("host", help="address of its CIC")
    c.add_argument("file")
    c.add_argument("--port", type=port_number, default=PORT)
    c.add_argument("--all", action="store_true", help="also the devices that replay leaves out, such as the telephone")
    c = add(commands, "mirror", mirror, "follow a real car live. Only reads from it")
    c.add_argument("host", help="address of its CIC")
    c.add_argument("--port", type=port_number, default=PORT)
    c = add(commands, "most", most, "send a MOST status message as a device of the car")
    c.add_argument("source", type=most_source, metavar="BLOCK:INSTANCE", help="sender, in hexadecimal, such as 15:0C")
    c.add_argument("function", type=most_function, help="in hexadecimal, such as C04")
    c.add_argument("data", type=bytes.fromhex, nargs="*", help="bytes in hexadecimal")
    c = add(commands, "listen", listen_most, "print what the CIC and the car tell each other on MOST, until Ctrl+C")
    c.add_argument("device", type=most_source, nargs="?", metavar="BLOCK:INSTANCE", help="only this one")

    usb = nested("usb", "USB sticks")
    c = add(usb, "plug", usb_plug, "plug a folder or a disk image, print its mount point")
    c.add_argument("path")
    c.add_argument("--usb0", action="store_true", help="also reachable as /fs/usb0, its path in the car")
    add(usb, "unplug", usb_unplug, "unmount and remove the stick")
    add(usb, "ls", usb_ls, "list the files of the last stick, with what the CIC wrote")
    c = add(usb, "get", usb_get, "copy a file out of the last stick")
    c.add_argument("path")
    c.add_argument("-o", "--output", metavar="FILE")

    net = nested("net", "USB network adapter")
    c = add(net, "plug", net_plug, "plug an adapter on a private network")
    c.add_argument("-p", "--port", dest="ports", type=forward, action="append", default=[], metavar="[PORT:]CIC_PORT",
                   help="open a port of the CIC to the programs of this computer")
    add(net, "show", net_show, "print the address and the open ports")
    add(net, "unplug", net_unplug, "remove the adapter")

    phone = nested("phone", "simulated Android phone, for Android Auto")
    c = add(phone, "plug", phone_plug, "plug a phone that has the accessory mode")
    c.add_argument("--to", type=address, default=ANDROID_AUTO, metavar="[HOST:]PORT",
                   help=f"TCP server that plays the phone's application (default: {ANDROID_AUTO[0]}:{ANDROID_AUTO[1]})")
    add(phone, "show", phone_show, "print the state of its application")
    add(phone, "unplug", phone_unplug, "remove the phone")

    snap = nested("snap", "snapshots of a running VM")
    add(snap, "ls", snap_ls, "list snapshots")
    for name, action, summary in (("save", snap_save, "take a snapshot"), ("load", snap_load, "go back to a snapshot"),
                                  ("rm", snap_rm, "delete a snapshot")):
        add(snap, name, action, summary).add_argument("snapshot", metavar="NAME")

    c = add(snap, "verify", snap_verify, "check snapshots without loading them")
    check = c.add_mutually_exclusive_group(required=True)
    check.add_argument("snapshot", nargs="?", metavar="NAME")
    check.add_argument("--all", action="store_true", help="check every snapshot listed by snap ls")
    c = add(snap, "prune", snap_prune, "delete snapshots of another engine, firmware or car")
    c.add_argument("--dry-run", action="store_true", help="list files and space that would be freed without deleting")

    eeprom = nested("eeprom", "the emulated EEPROM")
    c = add(eeprom, "read", eeprom_read, "print bytes")
    c.add_argument("address", type=integer)
    c.add_argument("length", type=integer, nargs="?", default=16)
    c = add(eeprom, "write", eeprom_write, "set bytes, without the guest")
    c.add_argument("address", type=integer)
    c.add_argument("data", help="hexadecimal")
    add(eeprom, "save", eeprom_save, "copy all of it to a file").add_argument("file")
    add(eeprom, "load", eeprom_load, "replace all of it with a file made by 'save'").add_argument("file")
    add(eeprom, "arm", eeprom_arm, "make the guest's next writes fail, and restart the trace") \
        .add_argument("faults", nargs="*", metavar="FAULT", help="see docs/agents.md; none to disarm")
    add(eeprom, "trace", eeprom_trace, "print the accesses since the last 'arm'")

    add(commands, "warp", warp, "skip the time the guest spends idle").add_argument("state", choices=("on", "off"))
    add(commands, "stats", stats, "print the engine's counters")
    add(commands, "activity", activity, "print who did what").add_argument("-a", "--all", action="store_true",
                                                                          help="for every VM")
    add(commands, "ui", ui, "open the interface").add_argument("--tab", action="store_true", help="in a browser tab")
    c = add(commands, "setup", setup, "verify or install the engine and install the firmware images")
    c.add_argument("firmware", nargs="?", metavar="DIR", help="folder with ifs.bin and flash.img")
    c.add_argument("--offline", action="store_true", help="never download the engine")
    c.add_argument("--engine-zip", metavar="FILE", help="install the engine from a local release ZIP")
    add(commands, "doctor", doctor, "check the installation") \
        .add_argument("--offline", action="store_true", help="check the files without contacting or starting a service")
    add(commands, "test", test, "check everything an installer needs, on a VM of its own") \
        .add_argument("--quick", action="store_true", help="without the reboot, which takes minutes")
    add(commands, "serve", serve, "run the service in the foreground") \
        .add_argument("--port", type=port_number, default=os.environ.get("CICVM_PORT", DEFAULT_PORT))
    add(commands, "quit", quit_service, "stop every VM and the service")
    return root


def needs_service(step) -> bool:
    return step.action not in (quit_service, record, snap_prune, play) and not (step.action is doctor and step.offline)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if reconfigure := getattr(stream, "reconfigure", None):
            reconfigure(encoding="utf-8", errors="replace")
    args = parser().parse_args(argv)
    try:
        if args.action in (serve, setup):
            return args.action(args)
        validate(args)
        offline = (args.action is play and args.check) or (args.action is doctor and args.offline)
        port = DEFAULT_PORT if offline else None
        vm = Client(args.vm, args.agent, port)
        if needs_service(args):
            vm.ensure_service()
        return args.action(vm, args) or 0
    except ApiError as e:
        emit(args, {"error": str(e), "http_status": e.status, "output": e.output, "status": FAILED}, e.output)
        print(f"cicvm: {e}", file=sys.stderr)
    except (OSError, HTTPException, ValueError, SetupError, re.error) as e:
        emit(args, {"error": str(e), "status": FAILED})
        print(f"cicvm: {e}", file=sys.stderr)
    except KeyboardInterrupt:
        pass
    return FAILED
