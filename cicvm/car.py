"""The car around the CIC: the processor that joins it to the MOST network, and the controls on that network.

The CIC is the master of the network. Once told that the network is up, it asks the other node which function blocks
it has, and its programs subscribe to them. Messages travel on `/dev/ipc/ioc/ch4`, the state of the network on `ch3`.
"""

from __future__ import annotations

import socket
import struct
import threading
import time

from .engine import LOOPBACK, free_ports

STATE, MESSAGES = 3, 4                  # channels of the auxiliary processor
CIC, NODE = 0x0100, 0x0101              # addresses on the network
SET, GET, STATUS = 0x00, 0x01, 0x0C
NET_BLOCK, FBLOCK_IDS, NOTIFICATION = 0x01, 0x000, 0x001

VEHICLE, PANEL, WHEEL, KNOB = (0x05, 0x00), (0x15, 0x0C), (0x15, 0x02), (0xE5, 0x01)
ROTATION, BUTTON, CONFIGURATION = 0xC10, 0xC20, 0xC30
VOLUME, POWER, WHEEL_VOLUME = 0xC01, 0xC04, 0x401
IGNITION, SPEED = 0x220, 0x221

JOIN = [
    "030000000000010300",               # version 1.3.0 of this protocol, as the CIC sends it
    "010018",                           # ready
    f"010008{CIC:04x}00",               # the CIC's address, first on the ring
    "01000200" "02000f",                # on: two nodes, 60 bytes of a frame for sound
    "010020" "0200",                    # two nodes instead of none: the CIC looks for them
]

IGNITION_ON = bytes([0, 0, 1, 1, 0, 0, 1, 0])
IGNITION_PERIOD = 2                     # the CIC forgets the ignition after 5 s

HMI = 0x1D
MAX_DATA = 238
MAX_VOLUME_STEPS = 4

# name: (field, direction, bits)
KEYS = {
    "push": (0x1E, 0, 1), "up": (HMI, 1, 0), "down": (HMI, 4, 0),
    "left": (HMI, 8, 0), "right": (HMI, 2, 0),
    "menu": (0, 0, 1), "back": (0, 0, 2), "option": (0, 0, 4), "radio": (0, 0, 8),
    "cd": (0, 0, 16), "nav": (0, 0, 32), "tel": (0, 0, 64),
    "power": None,                      # the volume knob
}

PRESENT = {
    (VEHICLE, IGNITION): IGNITION_ON, (VEHICLE, SPEED): bytes(2),
    (PANEL, VOLUME): bytes(2), (PANEL, POWER): bytes(1), (WHEEL, WHEEL_VOLUME): bytes(4),
}


def messages(frame: bytes):
    """The messages of a frame of channel 4: (block, function, operation, data)."""
    at = 2
    while at + 12 <= len(frame):
        _length, _node, block, instance, function, operation, _, size = struct.unpack_from(">BHBBHBBB", frame, at)
        yield (block, instance), function, operation, frame[at + 12:at + 12 + size]
        at += size + 14


class Car:
    def __init__(self):
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._socket.bind((LOOPBACK, 0))
        self._socket.settimeout(0.5)
        self.out_port = self._socket.getsockname()[1]
        self.in_port = free_ports(1)[0]
        self._position, self._count, self._sent, self._joined = 0x1000, 0, 0, False
        self.quiet = False              # while the CIC is paused
        self._last_ignition = 0.0
        self._lock = threading.RLock()
        self._configured = threading.Event()
        self._closed = False
        threading.Thread(target=self._listen, daemon=True, name="car").start()

    @property
    def state(self) -> tuple[int, int, int, bool]:
        """The car's half of a snapshot."""
        return self._position, self._count, self._sent, self._joined

    @state.setter
    def state(self, value: tuple[int, int, int, bool]) -> None:
        with self._lock:
            self._position, self._count, self._sent, self._joined = value

    def wait_for_hmi(self, timeout: float) -> bool:
        """True once the HMI has found the iDrive knob on the network and configured it."""
        return self._configured.wait(timeout)

    def turn(self, steps: int) -> None:
        """Positive is clockwise."""
        with self._lock:
            for _ in range(abs(steps)):
                self._position = (self._position + (1 if steps > 0 else -1)) & 0xFFFF
                self._send_position()

    def key(self, name: str, down: bool) -> None:
        if name == "power":
            self.message(*PANEL, POWER, bytes([down]))
            return
        field, direction, bits = KEYS[name]
        with self._lock:
            self.message(*KNOB, BUTTON, bytes([1, HMI, self._next(), down, direction if down else 0, field, bits]))

    def press(self, name: str, hold: float = 0.1) -> None:
        self.key(name, True)
        time.sleep(hold)
        self.key(name, False)

    def volume(self, steps: int) -> None:
        """Turn the volume knob. Positive is louder."""
        with self._lock:
            left = abs(steps)
            while left:
                n = min(left, MAX_VOLUME_STEPS)
                self.message(*PANEL, VOLUME, bytes([2 if steps > 0 else 1, n]))
                self.message(*PANEL, VOLUME, bytes(2))
                left -= n

    def message(self, block: int, instance: int, function: int, data: bytes) -> None:
        """Send a status message."""
        if len(data) > MAX_DATA:
            raise ValueError(f"a message holds at most {MAX_DATA} bytes")
        with self._lock:
            head = struct.pack(">BBBHBBHBBBBB", self._sent, 1, 11 + len(data), NODE, block, instance, function,
                               STATUS, 0, len(data), 0, 0xFF)
            self._sent = (self._sent + 1) & 0xFF
            self._send(MESSAGES, head + data + b"\xfa\xde")

    def close(self) -> None:
        self._closed = True
        self._socket.close()

    def _next(self) -> int:
        self._count = (self._count + 1) % 255  # The HMI drops a repeated count.
        return self._count

    def _send(self, channel: int, frame: bytes) -> None:
        self._socket.sendto(b"c %d " % channel + frame.hex().encode(), (LOOPBACK, self.in_port))

    def _send_position(self) -> None:
        self.message(*KNOB, ROTATION, struct.pack(">BBBHBB", 1, HMI, self._next(), self._position, 0x1E, 0))

    def _listen(self) -> None:
        while not self._closed:
            try:
                self._repeat_ignition()
                line = self._socket.recv(4096).decode()
                if line[:2] == "c ":
                    self._receive(int(line[2]), bytes.fromhex(line[4:]))
            except (TimeoutError, ConnectionResetError, ValueError):
                continue
            except OSError:
                return

    def _receive(self, channel: int, frame: bytes) -> None:
        if channel == STATE and frame[:2] == b"\x03\x00":
            self._join()
        elif channel == MESSAGES:
            for block, function, operation, data in messages(frame):
                self._answer(block, function, operation, data)

    def _repeat_ignition(self) -> None:
        if self._joined and not self.quiet and time.monotonic() - self._last_ignition > IGNITION_PERIOD:
            self._send_current(VEHICLE, IGNITION)
            self._last_ignition = time.monotonic()

    def _join(self) -> None:
        with self._lock:
            self._sent, self._joined = 0, True
            for event in JOIN:
                self._send(STATE, bytes.fromhex(event))

    def _answer(self, block: tuple[int, int], function: int, operation: int, data: bytes) -> None:
        with self._lock:
            if block[0] == NET_BLOCK and (function, operation) == (FBLOCK_IDS, GET):
                self.message(*block, FBLOCK_IDS, bytes(VEHICLE + PANEL + WHEEL + KNOB))
            elif function == NOTIFICATION and operation == SET:
                for i in range(3, len(data) - 1, 2):
                    self._send_current(block, data[i] << 8 | data[i + 1])
            elif (block, function, operation) == (KNOB, CONFIGURATION, SET) and len(data) >= 3:
                self.message(*KNOB, CONFIGURATION, bytes([1, HMI, data[2], 0]))
                self._send_position()
                self._configured.set()

    def _send_current(self, block: tuple[int, int], function: int) -> None:
        """A new subscriber first gets the present state."""
        if (block, function) == (KNOB, ROTATION):
            self._send_position()
        elif present := PRESENT.get((block, function)):
            self.message(*block, function, present)
