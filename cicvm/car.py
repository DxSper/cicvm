"""The car around the CIC: the processor that joins it to the MOST network, and the controls on that network.

The CIC is the master of the network. Once told that the network is up, it asks the other node which function blocks
it has, and its programs subscribe to them. Messages travel on `/dev/ipc/ioc/ch4`, the state of the network on `ch3`.
"""

from __future__ import annotations

import contextlib
import math
import socket
import struct
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from typing import NamedTuple

from .loopback import LOOPBACK, free_ports

STATE, MESSAGES = 3, 4                  # channels of the auxiliary processor
CIC, NODE = 0x0100, 0x0101              # addresses on the network
SET, GET, STATUS = 0x00, 0x01, 0x0C
NET_BLOCK, FBLOCK_IDS, NOTIFICATION = 0x01, 0x000, 0x001

VEHICLE, PANEL, WHEEL, KNOB = (0x05, 0x00), (0x15, 0x0C), (0x15, 0x02), (0xE5, 0x01)
CLUSTER = (0xE0, 0x00)
DEVICES = VEHICLE, PANEL, WHEEL, KNOB, CLUSTER
ROTATION, BUTTON, CONFIGURATION = 0xC10, 0xC20, 0xC30
VOLUME, POWER, WHEEL_VOLUME = 0xC01, 0xC04, 0x401
IGNITION, SPEED = 0x220, 0x221
RANGE, AVERAGES, CLOCK, SOUND = 0x504, 0x509, 0x515, 0x722      # of the instrument cluster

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
REMEMBERED = 4096                       # messages kept for `cicvm listen`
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
    (*VEHICLE, IGNITION): IGNITION_ON, (*CLUSTER, SOUND): bytes(1),
    (*PANEL, VOLUME): bytes(2), (*PANEL, POWER): bytes(1), (*WHEEL, WHEEL_VOLUME): bytes(4),
}
CLOCK_LAYOUT = ">HBBBBBBBH"
LASTING = VEHICLE, CLUSTER              # their messages tell a state, those of the controls an event


class Trip(NamedTuple):
    """What the car does: km/h, km and l/100 km."""
    speed: float = 0
    range: float = 500
    consumption: float = 7.5
    average_speed: float = 50

    def messages(self, *changed: str) -> dict[tuple[int, int, int], bytes]:
        """The messages that hold these values, or all of them."""
        speed, average, consumption = (round(10 * v) for v in (self.speed, self.average_speed, self.consumption))
        holders = (
            ({"speed"}, (*VEHICLE, SPEED), struct.pack(">H", speed)),
            ({"range"}, (*CLUSTER, RANGE), struct.pack(">HHHB", 0, round(self.range), 0, 1)),
            ({"consumption", "average_speed"}, (*CLUSTER, AVERAGES),
             struct.pack(">HHHHHBB", 0, average, average, consumption, consumption, 1, 1)),
        )
        return {key: data for values, key, data in holders if not changed or values & set(changed)}


class Message(NamedTuple):
    """One message on the network, in either direction."""
    time: float
    to_cic: bool
    block: int
    instance: int
    function: int
    operation: int
    data: str


def clock(now: datetime) -> bytes:
    no_weekday = 15
    return struct.pack(CLOCK_LAYOUT, 0, 5, now.hour, now.minute, now.second, now.day, no_weekday, now.month, now.year)


def clock_time(data: bytes) -> datetime:
    _, _, hour, minute, second, day, _, month, year = struct.unpack(CLOCK_LAYOUT, data)
    return datetime(year, month, day, hour, minute, second)


def messages(frame: bytes):
    """The messages of a frame of channel 4: (block, function, operation, data)."""
    at = 2
    while at + 12 <= len(frame):
        _length, _node, block, instance, function, operation, _, size = struct.unpack_from(">BHBBHBBB", frame, at)
        if at + 14 + size > len(frame):
            return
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
        self._trip = Trip()
        self._present = PRESENT | self._trip.messages()
        self._last_ignition, self._minute = 0.0, None
        self._ahead = 0.0               # of the clock of this computer, in seconds
        self._lock = threading.RLock()
        self._traffic: deque[Message] = deque(maxlen=REMEMBERED)
        self._messages = 0              # since the start
        self._configured = threading.Event()
        self._closed = False
        threading.Thread(target=self._listen, daemon=True, name="car").start()

    @property
    def state(self) -> list:
        """The car's half of a snapshot."""
        with self._lock:
            present = [[*key, data.hex()] for key, data in self._present.items()]
            return [self._position, self._count, self._sent, self._joined, self._trip, self._ahead, present]

    @state.setter
    def state(self, value: list) -> None:
        position, count, sent, joined, trip, ahead, present = self.decode_state(value)
        with self._lock:
            self._position, self._count, self._sent, self._joined = position, count, sent, joined
            self._trip, self._ahead, self._present = trip, ahead, present
            self._minute = None

    @staticmethod
    def decode_state(value: list) -> tuple:
        """Check the complete car state before changing the car or the engine."""
        position, count, sent, joined, trip, ahead, present = value
        if not isinstance(joined, bool) or not isinstance(present, list) or not math.isfinite(ahead):
            raise ValueError("invalid car state")
        try:
            struct.pack(">HBB", position, count, sent)
            if len(trip) != len(Trip._fields) or not all(math.isfinite(v) for v in trip):
                raise ValueError("invalid trip")
            trip = Trip(*trip)
            trip.messages()
            values = {}
            for block, instance, function, data in present:
                struct.pack(">BBH", block, instance, function)
                message = bytes.fromhex(data)
                if len(message) > MAX_DATA or function > 0xFFF:
                    raise ValueError("invalid MOST message")
                values[block, instance, function] = message
        except struct.error as e:
            raise ValueError("invalid car state") from e
        return position, count, sent, joined, trip, ahead, values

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
        try:
            time.sleep(hold)
        finally:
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

    @property
    def trip(self) -> Trip:
        """The last immutable set of readings. A status poll never sends a message."""
        return self._trip

    def drive(self, **values: float) -> Trip:
        """Change some values of the trip. Returns all of them."""
        if not values:
            return self.trip
        with self._lock:
            trip = self._trip._replace(**values)
            for key, data in trip.messages(*values).items():
                self.message(*key, data)
            self._trip = trip
            return trip

    def message(self, block: int, instance: int, function: int, data: bytes) -> None:
        """Send a status message. Those of the vehicle and of the cluster last: later subscribers get them too."""
        with self._lock:
            self._send_message(block, instance, function, data)
            if ((block, instance), function) == (CLUSTER, CLOCK):
                with contextlib.suppress(struct.error, ValueError):     # another time, which then goes on
                    self._ahead = (clock_time(data) - datetime.now()).total_seconds()
            elif (block, instance) in LASTING:
                self._present[block, instance, function] = data

    def traffic(self, start: int | None = None) -> tuple[list[Message], int]:
        """The messages from number `start`, and the number of the next one. Without `start`, only that number."""
        with self._lock:
            if start is None:
                return [], self._messages
            if start > self._messages:      # numbers of a VM that has been replaced
                start = 0
            new = min(self._messages - start, len(self._traffic))
            return list(self._traffic)[len(self._traffic) - new:], self._messages

    def _note(self, to_cic: bool, block: tuple[int, int], function: int, operation: int, data: bytes) -> None:
        self._traffic.append(Message(time.time(), to_cic, *block, function, operation, data.hex()))
        self._messages += 1

    def close(self) -> None:
        with self._lock:        # not between the two messages of one gesture
            self._closed = True
            self._socket.close()

    def _send_message(self, block: int, instance: int, function: int, data: bytes) -> None:
        if len(data) > MAX_DATA:
            raise ValueError(f"a message holds at most {MAX_DATA} bytes")
        with self._lock:
            head = struct.pack(">BBBHBBHBBBBB", self._sent, 1, 11 + len(data), NODE, block, instance, function,
                               STATUS, 0, len(data), 0, 0xFF)
            self._sent = (self._sent + 1) & 0xFF
            self._send(MESSAGES, head + data + b"\xfa\xde")
            self._note(True, (block, instance), function, STATUS, data)

    def _now(self) -> datetime:
        try:
            return datetime.now() + timedelta(seconds=self._ahead)
        except OverflowError:
            return datetime.max

    def _next(self) -> int:
        self._count = self._count % 254 + 1     # 01 to FE as in the car: the HMI drops FF and a repeated count
        return self._count

    def _send(self, channel: int, frame: bytes) -> None:
        self._socket.sendto(b"c %d " % channel + frame.hex().encode(), (LOOPBACK, self.in_port))

    def _send_position(self) -> None:
        self.message(*KNOB, ROTATION, struct.pack(">BBBHBB", 1, HMI, self._next(), self._position, 0x1E, 0))

    def _listen(self) -> None:
        while not self._closed:
            try:
                with self._lock:
                    self._repeat()
                line = self._socket.recv(65535).decode()
                if len(line) > 4 and line[:2] == "c ":
                    self._receive(int(line[2]), bytes.fromhex(line[4:]))
            except (TimeoutError, ConnectionResetError, ValueError, OverflowError):
                continue
            except OSError:
                return

    def _receive(self, channel: int, frame: bytes) -> None:
        if channel == STATE and frame[:2] == b"\x03\x00":
            self._join()
        elif channel == MESSAGES:
            for block, function, operation, data in messages(frame):
                self._answer(block, function, operation, data)

    def _repeat(self) -> None:
        if not self._joined or self.quiet:
            return
        if time.monotonic() - self._last_ignition > IGNITION_PERIOD:
            self._send_current(VEHICLE, IGNITION)
            self._last_ignition = time.monotonic()
        if self._now().minute != self._minute:
            self._minute = self._now().minute
            self._send_current(CLUSTER, CLOCK)

    def _join(self) -> None:
        with self._lock:
            self._sent, self._joined = 0, True
            for event in JOIN:
                self._send(STATE, bytes.fromhex(event))

    def _answer(self, block: tuple[int, int], function: int, operation: int, data: bytes) -> None:
        with self._lock:
            self._note(False, block, function, operation, data)
            if block[0] == NET_BLOCK and (function, operation) == (FBLOCK_IDS, GET):
                self._send_message(*block, FBLOCK_IDS, bytes(sum(DEVICES, ())))
            elif function == NOTIFICATION and operation == SET:
                for i in range(3, len(data) - 1, 2):
                    self._send_current(block, data[i] << 8 | data[i + 1])
            elif (block, function, operation) == (KNOB, CONFIGURATION, SET) and len(data) >= 3:
                self._send_message(*KNOB, CONFIGURATION, bytes([1, HMI, data[2], 0]))
                self._send_position()
                self._configured.set()
            elif operation == GET:
                self._send_current(block, function)

    def _send_current(self, block: tuple[int, int], function: int) -> None:
        """A new subscriber first gets the present state."""
        if (block, function) == (KNOB, ROTATION):
            self._send_position()
        elif (block, function) == (CLUSTER, CLOCK):
            self._send_message(*block, function, clock(self._now()))
        elif (present := self._present.get((*block, function))) is not None:
            self._send_message(*block, function, present)
