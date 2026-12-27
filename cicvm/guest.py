"""The two serial ports of the CIC that need someone at the other end."""

from __future__ import annotations

import re
import socket
import threading
import time

from .engine import connect


class ShellError(RuntimeError):
    pass


class CommandTimeout(ShellError):
    def __init__(self, command: str, output: str):
        super().__init__(f"no end after the time limit: {command}")
        self.output = output


class Shell:
    """The guest's root ksh. Its state (directory, variables) lasts between commands."""

    INTERRUPT = b"\x03"
    DRIVER_CRASH = re.compile(rb"\(devc-sersci\) terminated")

    def __init__(self, port: int):
        self._socket = connect(port)
        self._count = 0

    def run(self, command: str, timeout: float = 60) -> tuple[str, int]:
        """Return (output, exit status)."""
        if "\n" in command:
            raise ShellError("the command must fit on one line")
        self._count += 1
        # Quotes split the marker in the typed line, so that its echo cannot match.
        echo = b"_E''%d_$?_" % self._count
        end = re.compile(rb"_E%d_(\d+)_" % self._count)
        self.drain()
        self._socket.sendall(command.encode() + b"; echo " + echo + b"\n")
        data, deadline = b"", time.monotonic() + timeout
        while not (match := end.search(data)):
            left = deadline - time.monotonic()
            if left <= 0:
                self._socket.sendall(self.INTERRUPT)
                raise CommandTimeout(command, self._clean(data, echo))
            self._socket.settimeout(left)
            try:
                chunk = self._socket.recv(65536)
            except TimeoutError:
                continue
            if not chunk:
                raise ShellError("the VM closed its shell")
            data += chunk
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
