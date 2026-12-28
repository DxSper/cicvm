import contextlib
import socket
import threading
from types import SimpleNamespace

import pytest

from cicvm.console import SETTLED, Console
from cicvm.guest import CommandTimeout, Shell, ShellError, _host_load
from cicvm.knob import KEYS, Knob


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


@pytest.fixture
def knob():
    knob = Knob()
    receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    receiver.bind(("127.0.0.1", knob.in_port))
    receiver.settimeout(2)

    def receive():
        while (line := receiver.recv(4096)).startswith(b"c "):
            pass
        return bytes.fromhex(line[2:].decode())

    yield knob, receive
    knob.close()
    receiver.close()


def test_press_is_down_then_up(knob):
    knob, receive = knob
    for name, (field, direction, bits) in KEYS.items():
        knob.press(name, 0)
        down, up = receive(), receive()
        assert down[8:10] == up[8:10] == b"\x0c\x20"
        assert down[15:] == bytes([1, direction, field, bits])
        assert up[15:] == bytes([0, 0, field, bits])
        assert up[14] != down[14]


def test_turn_moves_one_step_at_a_time(knob):
    knob, receive = knob
    start = knob.state[0]
    knob.turn(-3)
    positions = [int.from_bytes(receive()[15:17], "big") for _ in range(3)]
    assert positions == [start - 1, start - 2, start - 3]
