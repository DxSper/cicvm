"""The two serial ports of the CIC that need someone at the other end."""

from __future__ import annotations

import contextlib
import re
import secrets
import socket
import threading
import time

import psutil

from .loopback import connect

BUSY = 0.9                      # host load above which a VM gets less than it needs
INTERRUPT_TIME = 3              # s, for a command to end after Ctrl+C


class ShellError(RuntimeError):
    pass


class LostOutput(ShellError):
    """The command ran, but what it printed is gone."""


class CommandTimeout(ShellError):
    def __init__(self, command: str, output: str, load: float):
        busy = f" (the computer was {load:.0%} busy, which slows the VM)" if load > BUSY else ""
        super().__init__(f"no end after the time limit: {command}{busy}")
        self.output = output


def _host_load(before, after) -> float:
    """Share of the processor in use between two psutil.cpu_times()."""
    total = after.user + after.system + after.idle - before.user - before.system - before.idle
    return 1 - (after.idle - before.idle) / total if total > 0 else 0.0


class Shell:
    """The guest's root ksh. Its state (directory, variables) lasts between commands, until one runs 'exit'."""

    # The first shell belongs to the start-up script, which goes on when it ends. The trap keeps Ctrl+C from ending it.
    NEST = b"trap : INT; while :; do ksh; echo _X''_$?_; done\n"
    EXITED = re.compile(rb"_X_(\d{1,3})_\r{0,2}\n# ")
    OVERLAP = 64         # more than the longest marker split across two serial reads
    INTERRUPT = b"\x03"
    # ksh is back at its prompt without having run the command.
    REFUSED = re.compile(rb"(syntax error: [^\r\n]*)\r*\n(?:\[\d+\] [^\n]*\n)*# $")
    DRIVER_CRASH = re.compile(rb"\(devc-sersci\) terminated")

    def __init__(self, port: int):
        self._socket = connect(port)

    def nest(self, timeout: float) -> None:
        """Run commands in a second shell, replaced each time it ends."""
        self._socket.sendall(self.NEST)
        self.run("true", timeout)

    def run(self, command: str, timeout: float = 60) -> tuple[str, int]:
        """Return (output, exit status)."""
        output, status = self.run_bytes(command, timeout)
        return output.decode("latin-1").replace("\r", ""), status

    def run_bytes(self, command: str, timeout: float = 60) -> tuple[bytes, int]:
        """Undo the terminal's LF to CRLF conversion. A CR in the original data must survive."""
        # The command cannot guess the mark. Quotes split it in the typed line, so that its echo cannot match.
        mark = secrets.token_hex(4).encode()
        echo = b"_E''%s_$?_" % mark
        end = re.compile(rb"_E%s_(\d{1,3})_" % mark)
        # A signal during dup2 makes ksh lose its standard output: say so on the other one, and restore it.
        lost = b"_L%s_" % mark
        rescue = b" || { echo _L''%s_ >&2; exec >&2; }" % mark
        self.drain()
        self._socket.settimeout(timeout)
        before = psutil.cpu_times()
        # With eval, ksh reads every line before it runs one, and "&" or "#" may end the command.
        typed = b"eval '%s'; echo " % command.encode().replace(b"'", b"'\\''")
        self._socket.sendall(typed + echo + rescue + b"\n")
        data, deadline = bytearray(), time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                self._interrupt()
                output = self._clean(data, echo).decode("latin-1").replace("\r", "")
                raise CommandTimeout(command, output, _host_load(before, psutil.cpu_times()))
            self._socket.settimeout(left)
            try:
                chunk = self._socket.recv(65536)
            except TimeoutError:
                continue
            if not chunk:
                raise ShellError("the VM closed its shell")
            start = max(0, len(data) - self.OVERLAP)
            data.extend(chunk)
            if data.find(lost, start) >= 0:
                raise LostOutput(f"the CIC's shell lost the output of: {command} (it works again)")
            if self.DRIVER_CRASH.search(data, start):
                raise ShellError("the CIC's serial driver crashed: load a snapshot or reboot")
            if match := end.search(data, start) or self.EXITED.search(data, start):
                return self._clean(data[:match.start()], echo), int(match[1])
            if data.endswith(b"# ") and (refused := self.REFUSED.search(data.partition(echo)[2])):
                raise ShellError(refused[1].decode("latin-1"))

    def _interrupt(self) -> None:
        """Stop the command and wait for the prompt: what is typed before it can be lost."""
        self._socket.sendall(self.INTERRUPT)
        data, deadline = b"", time.monotonic() + INTERRUPT_TIME
        with contextlib.suppress(TimeoutError):
            while not data.endswith(b"# ") and (left := deadline - time.monotonic()) > 0:
                self._socket.settimeout(left)
                if not (chunk := self._socket.recv(65536)):
                    return
                data = (data + chunk)[-2:]

    @staticmethod
    def _clean(data: bytes | bytearray, echo: bytes) -> bytes:
        head, found, rest = data.partition(echo)
        body = rest.partition(b"\n")[2] if found else head
        return bytes(body).replace(b"\r\n", b"\n")

    def drain(self) -> None:
        deadline = time.monotonic() + INTERRUPT_TIME
        self._socket.settimeout(0)
        with contextlib.suppress(OSError):
            while time.monotonic() < deadline and self._socket.recv(65536):
                pass

    def close(self) -> None:
        self._socket.close()


class Gps(threading.Thread):
    """The CIC start-up waits for its GPS receiver to introduce itself."""

    RESET = b"EXT_GPSRESET"
    BANNER = ("u-blox ag - www.u-blox.com", "ANTARIS ATR0620", "ROM CORE 3.00 (27004) Oct 18 2004")

    def __init__(self, port: int):
        super().__init__(daemon=True, name="gps")
        self._port = port
        self._closed = threading.Event()
        self.start()

    def run(self) -> None:
        try:
            with connect(self._port) as s:
                s.settimeout(0.5)
                self._introduce(s)
                tail = b""
                while not self._closed.is_set():
                    try:
                        data = s.recv(4096)
                    except TimeoutError:
                        continue
                    if not data:
                        return
                    tail += data
                    if self.RESET in tail:
                        self._introduce(s)
                        tail = b""
                    tail = tail[-len(self.RESET):]
        except OSError:
            pass  # The VM stopped.

    def _introduce(self, s: socket.socket) -> None:
        self._closed.wait(0.3)
        for text in self.BANNER:
            body = f"GPTXT,01,01,02,{text}"
            checksum = 0
            for byte in body.encode():
                checksum ^= byte
            s.sendall(f"${body}*{checksum:02X}\r\n".encode())

    def close(self) -> None:
        self._closed.set()
