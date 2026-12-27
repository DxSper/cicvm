"""The two serial ports of the CIC that need someone at the other end."""

from __future__ import annotations

import re
import socket
import threading
import time

import psutil

from .engine import connect

BUSY = 0.9                      # host load above which VMs, of low priority, wait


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
    """The guest's root ksh. Its state (directory, variables) lasts between commands."""

    INTERRUPT = b"\x03"
    # ksh is back at its prompt without having run the command.
    REFUSED = re.compile(rb"syntax error: [^\r\n]*\r*\n# $")
    REASON = re.compile(rb"syntax error: [^\r\n]*")
    DRIVER_CRASH = re.compile(rb"\(devc-sersci\) terminated")

    def __init__(self, port: int):
        self._socket = connect(port)
        self._count = 0

    def run(self, command: str, timeout: float = 60) -> tuple[str, int]:
        """Return (output, exit status)."""
        self._count += 1
        # Quotes split the marker in the typed line, so that its echo cannot match.
        echo = b"_E''%d_$?_" % self._count
        end = re.compile(rb"_E%d_(\d+)_" % self._count)
        # A signal during dup2 makes ksh lose its standard output: say so on the other one, and restore it.
        lost = b"_L%d_" % self._count
        rescue = b" || { echo _L''%d_ >&2; exec >&2; }" % self._count
        self.drain()
        before = psutil.cpu_times()
        # Braces: ksh reads all the lines before it runs them, and "&" or "#" may end the command.
        self._socket.sendall(b"{ " + command.encode() + b"\n}; echo " + echo + rescue + b"\n")
        data, deadline = b"", time.monotonic() + timeout
        while not (match := end.search(data)):
            left = deadline - time.monotonic()
            if left <= 0:
                self._socket.sendall(self.INTERRUPT)
                raise CommandTimeout(command, self._clean(data, echo),
                                     _host_load(before, psutil.cpu_times()))
            self._socket.settimeout(left)
            try:
                chunk = self._socket.recv(65536)
            except TimeoutError:
                continue
            if not chunk:
                raise ShellError("the VM closed its shell")
            data += chunk
            if lost in data:
                raise LostOutput(f"the CIC's shell lost the output of: {command} (it works again)")
            if self.REFUSED.search(data.partition(echo)[2]):
                raise ShellError(self.REASON.search(data)[0].decode("latin-1"))
            if self.DRIVER_CRASH.search(data):
                raise ShellError("the CIC's serial driver crashed: load a snapshot or reboot")
        return self._clean(data[:match.start()], echo), int(match[1])

    @staticmethod
    def _clean(data: bytes, echo: bytes) -> str:
        head, found, rest = data.partition(echo)
        body = rest.partition(b"\n")[2] if found else head
        return body.decode("latin-1").replace("\r", "")

    def drain(self) -> None:
        self._socket.settimeout(0)
        try:
            while self._socket.recv(65536):
                pass
        except OSError:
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
                    tail = (tail + data)[-64:]
                    if self.RESET in tail:
                        tail = b""
                        self._introduce(s)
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
