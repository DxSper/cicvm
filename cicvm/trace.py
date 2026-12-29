"""The CIC's own trace, which it sends to whoever connects to its TCP port 7331."""

from __future__ import annotations

import re
import socket
from collections.abc import Iterable, Iterator
from typing import NamedTuple

PORT = 7331
STATUS_LINE = re.compile(r"\[([0-9A-F]{2}):([0-9A-F]{2})=>HMI (\d+):(\d\d):(\d\d\.\d+)\] "
                         r"0x([0-9A-Fa-f]+) 0xC - \((\d+)\) ?((?:[0-9A-F]{2}(?: |$))*)")


class Status(NamedTuple):
    time: float
    block: tuple[int, int]
    function: int
    data: bytes


def listen(host: str, port: int) -> Iterator[str]:
    """The lines of a running CIC, until it closes the connection. Nothing is ever sent to it."""
    with socket.create_connection((host, port), timeout=10) as connection:
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        connection.settimeout(0.5)      # on Windows, Ctrl+C does not interrupt a wait
        rest = ""
        while True:
            try:
                received = connection.recv(65536).decode("latin-1")
            except TimeoutError:
                continue
            if not received:
                if rest:
                    yield rest
                return
            *lines, rest = (rest + received).split("\n")
            yield from lines


def statuses(lines: Iterable[str]) -> Iterator[Status]:
    """What the devices of the car told the HMI. Messages that the trace cuts short are left out."""
    for line in lines:
        if not (found := STATUS_LINE.search(line.rstrip("\r\n"))):
            continue
        block, instance, h, m, s, function, size, data = found.groups()
        content = bytes.fromhex(data)[:int(size)]       # the same bytes follow as text, and may look like more
        if len(content) == int(size):
            yield Status(3600 * int(h) + 60 * int(m) + float(s), (int(block, 16), int(instance, 16)),
                         int(function, 16), content)
