import contextlib
import socket
import threading
from types import SimpleNamespace

import pytest

from cicvm.console import SETTLED, Console
from cicvm.guest import CommandTimeout, Shell, ShellError, _host_load


@pytest.fixture
def ksh():
    """A serial port with a shell behind it: echoes the lines, then answers."""
    server = socket.create_server(("127.0.0.1", 0))
    replies = {}

    def serve():
        connection, _ = server.accept()
        with connection, contextlib.suppress(ConnectionResetError):
            while line := connection.recv(4096):
                command, _, echo = line.decode().removeprefix("eval '").partition("'; echo ")
                command = command.replace("'\\''", "'")
                connection.sendall(line.replace(b"\n", b"\r\n"))
                if command not in replies:
                    continue
                output, status = replies[command]
                if status is None:
                    connection.sendall(f"{output}\r\n# ".encode())
                    continue
                if output == "LOST":
                    output = echo.partition("echo ")[2].partition(" ")[0].replace("''", "") + "\r\n"
                    connection.sendall(output.encode())
                    continue
                marker = echo.partition(" || ")[0].replace("''", "").replace("$?", str(status))
                if isinstance(output, bytes):
                    connection.sendall(output.replace(b"\n", b"\r\n"))
                    output = ""
                connection.sendall(f"{output}{marker}\r\n# ".encode())

    threading.Thread(target=serve, daemon=True).start()
    shell = Shell(server.getsockname()[1])
    yield shell, replies
    shell.close()
    server.close()


def test_output_and_status(ksh):
    shell, replies = ksh
    replies["uname -s"] = ("QNX\r\n", 0)
    replies["cat nothing"] = ("cat: nothing: No such file\r\n", 1)
    replies["echo -n abc"] = ("abc", 0)
    assert shell.run("uname -s", 5) == ("QNX\n", 0)
    assert shell.run("cat nothing", 5) == ("cat: nothing: No such file\n", 1)
    assert shell.run("echo -n abc", 5) == ("abc", 0)


def test_binary_shell_preserves_every_byte_and_literal_line_endings(ksh):
    shell, replies = ksh
    data = bytes(range(256)) + b"\r\n\r\r\n\n\0\r"
    replies["binary"] = (data, 0)
    assert shell.run_bytes("binary", 5) == (data, 0)
    assert shell.run("binary", 5) == (data.decode("latin-1").replace("\r", ""), 0)


@pytest.mark.parametrize(("idle", "blamed"), [(5, True), (50, False)])
def test_timeout_names_a_busy_computer(idle, blamed):
    before = SimpleNamespace(user=10, system=10, idle=10)
    after = SimpleNamespace(user=10 + 90 - idle, system=20, idle=10 + idle)
    message = str(CommandTimeout("ls", "", _host_load(before, after)))
    assert ("95% busy" in message) == blamed


def test_timeout(ksh):
    with pytest.raises(CommandTimeout):
        ksh[0].run("sleep 100", 0.2)


def test_driver_crash_is_reported_at_once(ksh):
    shell, replies = ksh
    replies["cat"] = ("Process 2 (devc-sersci) terminated SIGSEGV code=1\r\n", 0)
    with pytest.raises(ShellError, match="serial driver crashed"):
        shell.run("cat", 5)


def test_lost_output_is_reported_at_once(ksh):
    shell, replies = ksh
    replies["ls"] = ("LOST", 0)
    with pytest.raises(ShellError, match="lost the output of: ls"):
        shell.run("ls", 5)


@pytest.mark.parametrize("command", ["sleep 9 &", "ls # all", "echo 'a b'", "echo a\necho b"])
def test_command_shapes(ksh, command):
    shell, replies = ksh
    replies[command] = ("done\r\n", 0)
    assert shell.run(command, 5) == ("done\n", 0)


def test_syntax_error_is_reported_at_once(ksh):
    shell, replies = ksh
    replies["ls )"] = (": syntax error: `}' unexpected", None)
    with pytest.raises(ShellError, match="syntax error"):
        shell.run("ls )", 5)


def test_exit_gives_its_status(ksh):
    shell, replies = ksh
    replies["echo bye; exit 7"] = ("bye\r\n_X_7_\r\n# ", None)
    assert shell.run("echo bye; exit 7", 5) == ("bye\n", 7)


def test_exit_text_in_command_or_output_is_not_a_status(ksh):
    shell, replies = ksh
    replies["echo _X_97_"] = ("_X_97_\r\n", 0)
    assert shell.run("echo _X_97_", 5) == ("_X_97_\n", 0)


@pytest.mark.parametrize("reply", [b"_E12345678_127_", b"_X_127_\r\n# "])
def test_markers_split_across_serial_reads(monkeypatch, reply):
    monkeypatch.setattr("cicvm.guest.secrets.token_hex", lambda _: "12345678")
    shell = Shell.__new__(Shell)
    output = b"x" * 100_000
    chunks = iter([output] + [bytes([byte]) for byte in reply])

    class Serial:
        def settimeout(self, timeout):
            self.timeout = timeout

        def sendall(self, line):
            assert b"_E''12345678_" in line

        def recv(self, size):
            if not self.timeout:
                raise BlockingIOError
            return next(chunks)

    shell._socket = Serial()
    assert shell.run("large") == (output.decode(), 127)


def test_console_wait(tmp_path):
    log = tmp_path / "console.log"
    log.write_bytes(b"first\r\nsecond value=1\r\npartial val")
    console = Console(log)
    line, offset = console.wait(r"value=\d", 0, 1)
    assert line == "second value=1"
    assert console.wait("val", offset, 0.2) == (None, offset)
    with log.open("ab") as f:
        f.write(b"ue=2\n")
    assert console.wait(r"value=\d", offset, 1)[0] == "partial value=2"


def test_console_stops_waiting_with_the_vm(tmp_path):
    assert Console(tmp_path / "absent").wait("x", 0, 60, alive=lambda: False) == (None, 0)


def test_boot_progress(tmp_path):
    log = tmp_path / "console.log"
    log.write_bytes(b"GPS::Loaded\n")
    assert 0 < Console(log).progress() < 1
    log.write_bytes(SETTLED + b"\n")
    assert Console(log).progress() == 1
