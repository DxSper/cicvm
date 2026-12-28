import socket
import time

import pytest

from cicvm import cli
from cicvm.phone import ANDROID_AUTO, Phone


def server():
    s = socket.create_server(("127.0.0.1", 0))
    s.settimeout(5)
    return s, s.getsockname()


def accept(s):
    connection = s.accept()[0]
    connection.settimeout(5)
    return connection


@pytest.fixture
def engine():
    with server()[0] as s:
        yield s


def until(condition):
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_each_session_calls_the_application_once_the_cic_speaks(engine):
    application, address = server()
    phone = Phone(engine.getsockname()[1], address)
    try:
        for first in b"one", b"two":
            cic = accept(engine)
            application.settimeout(0.2)
            with pytest.raises(TimeoutError):
                application.accept()
            application.settimeout(5)
            cic.sendall(first)
            app = accept(application)
            assert app.recv(10) == first
            app.sendall(b"answer")
            assert cic.recv(10) == b"answer"
            assert phone.status()["connected"]
            cic.close()
            assert app.recv(10) == b""
    finally:
        phone.close()
        application.close()


def test_application_that_hangs_up(engine):
    application, address = server()
    phone = Phone(engine.getsockname()[1], address)
    try:
        cic = accept(engine)
        cic.sendall(b"hello")
        app = accept(application)
        app.recv(10)
        app.sendall(b"last words")
        app.close()
        assert cic.recv(20) == b"last words"
        assert cic.recv(20) == b""
        accept(engine).close()
    finally:
        phone.close()
        application.close()


def test_no_application(engine):
    application, address = server()
    application.close()
    phone = Phone(engine.getsockname()[1], address)
    try:
        cic = accept(engine)
        cic.sendall(b"hello")
        until(lambda: "does not answer" in phone.status()["error"])
        assert cic.recv(10) == b""
    finally:
        phone.close()


def test_address():
    assert cli.address("5277") == ANDROID_AUTO
    assert cli.address("pc:6000") == ("pc", 6000)
    for text in "pc:", "0", "70000", "x":
        with pytest.raises(ValueError):
            cli.address(text)
