"""The iDrive controller as the CIC sees it: MOST telegrams of function block 0xE5.

The HMI gets them directly. As in the car, programs also read them from `/dev/ipc/ioc/ch4`, where any other message
can be sent too.
"""

from __future__ import annotations

import socket
import threading
import time

from .engine import LOOPBACK, free_ports

BLOCK = 0xE5
ROTATION, BUTTON, CONFIGURATION = 0xC10, 0xC20, 0xC30
ANNOUNCE = "000c0701000100000102e501"
HMI = 0x1D
STATUS = 0x0C
MAX_DATA = 238

# name: (field, direction, bits)
KEYS = {
    "push": (0x1E, 0, 1), "up": (HMI, 1, 0), "down": (HMI, 4, 0),
    "left": (HMI, 8, 0), "right": (HMI, 2, 0),
    "menu": (0, 0, 1), "back": (0, 0, 2), "option": (0, 0, 4), "radio": (0, 0, 8),
    "cd": (0, 0, 16), "nav": (0, 0, 32), "tel": (0, 0, 64),
}


class Knob:
    def __init__(self):
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._socket.bind((LOOPBACK, 0))
        self._socket.settimeout(0.5)
        self.out_port = self._socket.getsockname()[1]
        self.in_port = free_ports(1)[0]
        self._position, self._count, self._sent = 0x1000, 0, 0
        self._lock = threading.RLock()
        self._configured = threading.Event()
        self._closed = False
        threading.Thread(target=self._listen, daemon=True, name="knob").start()

    @property
    def state(self) -> tuple[int, int]:
        """The controller's half of a snapshot."""
        return self._position, self._count

    @state.setter
    def state(self, value: tuple[int, int]) -> None:
        with self._lock:
            self._position, self._count = value

    def announce(self, timeout: float = 60) -> bool:
        """Needed once after each start of the CIC. True when the HMI has accepted the knob."""
        self._configured.clear()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self._send(ANNOUNCE)
            if self._configured.wait(10):
                return True
        return False

    def turn(self, steps: int) -> None:
        """Positive is clockwise."""
        with self._lock:
            for _ in range(abs(steps)):
                self._position = (self._position + (1 if steps > 0 else -1)) & 0xFFFF
                self._send_position()

    def key(self, name: str, down: bool) -> None:
        field, direction, bits = KEYS[name]
        with self._lock:
            self._status(BUTTON, [1, HMI, self._next(), int(down), direction if down else 0,
                                  field, bits])

    def press(self, name: str, hold: float = 0.1) -> None:
        self.key(name, True)
        time.sleep(hold)
        self.key(name, False)

    def message(self, block: int, instance: int, function: int, data: bytes) -> None:
        """Send a MOST status message on channel 4 of the IOC."""
        if len(data) > MAX_DATA:
            raise ValueError(f"a message holds at most {MAX_DATA} bytes")
        with self._lock:
            head = [self._sent, 1, 11 + len(data), 0, 0, block, instance, function >> 8, function & 0xFF,
                    STATUS, 0, len(data), 0, 0xFF]
            self._sent = (self._sent + 1) & 0xFF
        frame = bytes(head) + data + b"\xfa\xde"
        self._socket.sendto(b"c 4 " + frame.hex().encode(), (LOOPBACK, self.in_port))

    def close(self) -> None:
        self._closed = True
        self._socket.close()

    def _next(self) -> int:
        self._count = (self._count + 1) % 255  # The HMI drops a repeated count.
        return self._count

    def _send(self, telegram: str) -> None:
        self._socket.sendto(b"t " + telegram.encode(), (LOOPBACK, self.in_port))

    def _status(self, function: int, data: list[int]) -> None:
        head = [0, 12 + len(data), 2, 0, 1, 2, BLOCK, 1, function >> 8, function & 0xFF, STATUS, 1]
        self._send(bytes(head + data).hex())
        self.message(BLOCK, 1, function, bytes(data))

    def _send_position(self) -> None:
        self._status(ROTATION, [1, HMI, self._next(), self._position >> 8,
                                self._position & 0xFF, 0x1E, 0])

    def _listen(self) -> None:
        while not self._closed:
            try:
                packet = self._socket.recv(4096)
            except (TimeoutError, ConnectionResetError):
                continue
            except OSError:
                return
            try:
                telegram = bytes.fromhex(packet[2:].decode()) if packet[:2] == b"x " else b""
            except ValueError:
                continue
            if len(telegram) >= 12 and telegram[6] == BLOCK and not telegram[10]:
                self._answer(telegram[8] << 8 | telegram[9], telegram[12:])

    def _answer(self, function: int, data: bytes) -> None:
        with self._lock:
            if function == 1 and b"\x0c\x10" in data:
                self._send_position()
            elif function == CONFIGURATION and len(data) >= 3:
                self._status(CONFIGURATION, [1, HMI, data[2], 0])
                self._send_position()
                self._configured.set()
