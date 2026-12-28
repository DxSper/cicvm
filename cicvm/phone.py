"""The application of the simulated Android phone: a TCP program that takes each accessory session."""

from __future__ import annotations

import contextlib
import socket
import threading

from .loopback import LOOPBACK, connect

ANDROID_AUTO = LOOPBACK, 5277   # "head unit server" of Android Auto, once forwarded with adb


def _close(s: socket.socket) -> None:
    # To wake up a thread that reads from it, Linux needs the shutdown and Windows the close.
    with contextlib.suppress(OSError):
        s.shutdown(socket.SHUT_RDWR)
    s.close()


class Phone:
    """Joins the phone in the engine to a TCP server.

    The server is called when the CIC sends its first bytes, not before: a head unit speaks first,
    and Android Auto expects it to. Each time the CIC asks for the accessory mode, the engine drops
    the connection, and the next session gets a new one.
    """

    def __init__(self, port: int, target: tuple[str, int]):
        self._port, self._target = port, target
        self._sockets: list[socket.socket] = []
        self._closed = threading.Event()
        self._lock = threading.Lock()
        self.connected, self.error = False, ""
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def status(self) -> dict:
        host, port = self._target
        return {"to": f"{host}:{port}", "connected": self.connected, "error": self.error}

    def close(self) -> None:
        self._closed.set()
        self._hang_up()
        self._thread.join(10)

    def _run(self) -> None:
        while not self._closed.is_set():
            with contextlib.suppress(OSError):
                self._session(self._keep(connect(self._port, 1)))
            self.connected = False
            self._hang_up()
            self._closed.wait(0.05)

    def _session(self, cic: socket.socket) -> None:
        cic.settimeout(None)
        first = cic.recv(65536)
        if not first:
            return
        try:
            app = self._keep(socket.create_connection(self._target, 5))
        except OSError as e:
            self.error = f"{self._target[0]}:{self._target[1]} does not answer: {e.strerror or e}"
            return
        app.settimeout(None)
        app.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.connected, self.error = True, ""
        app.sendall(first)
        back = threading.Thread(target=self._pump, args=(app, cic), daemon=True)
        back.start()
        self._pump(cic, app)
        back.join()

    @staticmethod
    def _pump(source: socket.socket, sink: socket.socket) -> None:
        with contextlib.suppress(OSError):
            while data := source.recv(65536):
                sink.sendall(data)
        _close(source)
        _close(sink)

    def _keep(self, s: socket.socket) -> socket.socket:
        with self._lock:
            self._sockets.append(s)
        if self._closed.is_set():
            self._hang_up()
        return s

    def _hang_up(self) -> None:
        with self._lock:
            sockets, self._sockets = self._sockets, []
        for s in sockets:
            _close(s)
