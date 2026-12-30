import json
import os
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, call

import psutil
import pytest

from cicvm import cli, client


def test_conditional_screenshot_uses_etag_and_still_works_with_older_services(monkeypatch):
    connection = Mock()
    monkeypatch.setattr(client.http.client, "HTTPConnection", Mock(return_value=connection))
    vm = client.Client("one")
    response = connection.getresponse.return_value
    response.status = 200
    response.read.return_value = b"first"
    response.getheader.return_value = '"frame1"'
    assert vm.screenshot_if_changed() == (b"first", '"frame1"')
    assert "If-None-Match" not in connection.request.call_args.args[3]
    response.status = 304
    assert vm.screenshot_if_changed('"frame1"') == (None, '"frame1"')
    assert connection.request.call_args.args[3]["If-None-Match"] == '"frame1"'
    response.read.assert_called_once()
    with pytest.raises(ConnectionError):
        vm.screenshot_if_changed()
    response.status = 200
    response.read.return_value = b"legacy"
    response.getheader.return_value = None
    assert vm.screenshot_if_changed('"frame1"') == (b"legacy", None)


def test_capture_uses_short_reads_and_distinct_folders_without_modifying_a_vm(tmp_path, monkeypatch):
    seen = []

    def request(self, method, path, body=None):
        assert self.read_timeout == client.CAPTURE_TIMEOUT and self.port == 12345
        assert method == "GET" and body is None and self.agent == "test"
        seen.append(path)
        if path.endswith("/screen.png"):
            return b"png"
        if "/log?" in path:
            return json.dumps({"text": "test\n", "offset": 70001}).encode()
        return b'{"state":"ready","log":70000,"paused":true,"usb":{"path":"private"}}'

    monkeypatch.setattr(client.Client, "_request", request)
    vm = client.Client("test", "test", 12345)
    folder = vm.capture(tmp_path / "out", "step 5")
    assert seen == ["/api/vms/test", "/api/vms/test/screen.png", "/api/vms/test/log?from=4464"]
    assert (folder / "screen.png").read_bytes() == b"png"
    assert (folder / "log.txt").read_bytes() == b"test\n"
    info = json.loads((folder / "status.json").read_text())
    assert info["vm"] == "test" and info["label"] == "step 5" and info["paused"]
    assert info["errors"] == {} and "usb" not in info
    assert folder != vm.capture(tmp_path / "out")
    assert vm.read_timeout > client.CAPTURE_TIMEOUT


def test_capture_preserves_partial_results_and_bounds_the_log(tmp_path, monkeypatch):
    monkeypatch.setattr(client.Client, "status", Mock(side_effect=TimeoutError("no response")))
    monkeypatch.setattr(client.Client, "screenshot", Mock(side_effect=client.ApiError(409, {"error": "no display"})))
    monkeypatch.setattr(client.Client, "log", lambda self, offset: ("old" + "A" * client.CAPTURE_LOG, 99999))
    folder = client.Client().capture(tmp_path)
    assert not (folder / "screen.png").exists()
    assert (folder / "log.txt").read_bytes() == b"A" * client.CAPTURE_LOG
    info = json.loads((folder / "status.json").read_text())
    assert info["errors"] == {"screen": "no display", "status": "no response"}


def test_named_snapshot_start_cannot_be_ignored_by_an_older_service():
    vm = client.Client("one")
    vm.call = Mock()
    vm.start(snapshot="my-file")
    vm.call.assert_called_once_with("POST", "/api/vms/one/snapshots/my-file/start", None)
    with pytest.raises(ValueError):
        vm.start(cold=True, snapshot="name")
    vm.call.assert_called_once()


def test_stalled_service_does_not_trigger_a_second_launch(monkeypatch):
    monkeypatch.setattr(client, "_port_free", lambda port: False)
    connection = Mock()
    connection.return_value.getresponse.side_effect = TimeoutError
    spawn = Mock()
    monkeypatch.setattr(client.http.client, "HTTPConnection", connection)
    monkeypatch.setattr(client.subprocess, "Popen", spawn)
    with pytest.raises(TimeoutError, match="port 9876"):
        client.Client(port=9876).ensure_service()
    connection.assert_called_once_with("127.0.0.1", 9876, timeout=client.HEALTH_TIMEOUT)
    connection.return_value.close.assert_called_once()
    spawn.assert_not_called()


def test_absent_service_is_not_running(monkeypatch):
    monkeypatch.setattr(client, "_port_free", lambda port: False)
    monkeypatch.setattr(client.Client, "_request", Mock(side_effect=ConnectionRefusedError))
    assert not client.Client().running()


def test_port_check_releases_the_port_and_respects_a_listener():
    with socket.create_server((client.HOST, 0)) as listener:
        port = listener.getsockname()[1]
        assert not client._port_free(port)
    assert client._port_free(port)
    assert client._port_free(port)


@pytest.mark.skipif(os.name != "nt", reason="Windows waits for a refusal on loopback")
def test_idle_windows_service_does_not_need_a_connection(monkeypatch):
    probe = Mock(return_value=True)
    monkeypatch.setattr(client, "_port_free", probe)
    service = client.Client(port=24415)
    service.health = Mock()
    assert not service.running()
    probe.assert_called_once_with(24415)
    service.health.assert_not_called()


@pytest.mark.parametrize("reply", [b"{}", b"[]", b"no service", b'{"version":"123"}'])
def test_unrelated_response_cannot_trigger_a_launch_or_a_quit(monkeypatch, reply):
    monkeypatch.setattr(client, "_port_free", lambda port: False)
    request, spawn = Mock(return_value=reply), Mock()
    monkeypatch.setattr(client.Client, "_request", request)
    monkeypatch.setattr(client.subprocess, "Popen", spawn)
    assert cli.main(["quit"]) == cli.FAILED
    with pytest.raises(ConnectionError, match="health report"):
        client.Client().ensure_service()
    assert request.call_args_list == [call("GET", "/api/health", None)] * 2
    spawn.assert_not_called()


def test_different_home_cannot_receive_commands_or_be_stopped(tmp_path, monkeypatch, capsys):
    a, b = tmp_path / "home-a", tmp_path / "home-b"
    a.mkdir()
    b.mkdir()
    report = {"version": "1", "engine": "e", "firmware": "f", "home": str(a), "problems": []}
    monkeypatch.setattr(client, "_port_free", lambda port: False)
    monkeypatch.setattr(client.Client, "health", Mock(return_value=report))
    monkeypatch.setattr(client.Client, "call", Mock(side_effect=AssertionError("contacted another home")))
    monkeypatch.setenv("CICVM_HOME", str(b))
    for words in (["quit"], ["key", "back"], ["up"]):
        assert cli.main(words) == cli.FAILED
        err = capsys.readouterr().err
        assert "CICVM_HOME" in err and "CICVM_PORT" in err
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CICVM_HOME", "home-b/../home-a")
    assert client.Client().running()
    monkeypatch.delenv("CICVM_HOME")
    assert client.Client().running()


def test_concurrent_clients_start_one_service(tmp_path, monkeypatch):
    monkeypatch.setenv("CICVM_HOME", str(tmp_path))
    count = 5
    barrier = threading.Barrier(count)
    launched = threading.Event()
    launches = []

    def run(_):
        service = client.Client()
        def start(home):
            launches.append(home)
            launched.set()
        service.running = launched.is_set
        service._start_service = start
        barrier.wait(timeout=5)
        service.ensure_service()

    with ThreadPoolExecutor(count) as pool:
        list(pool.map(run, range(count)))
    assert launches == [tmp_path]


def test_relative_paths_survive_the_service_working_directory(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.chdir(tmp_path)
    values = {"CICVM_HOME": "home", "CICVM_ENGINE": "engine", "CICVM_FIRMWARE": "my images"}
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    launch = Mock()
    monkeypatch.setattr(client.subprocess, "Popen", launch)
    service = client.Client()
    service.running = Mock(return_value=True)
    service._start_service(home)
    options = launch.call_args.kwargs
    assert options["cwd"] == home
    assert all(options["env"][key] == str(tmp_path / value) for key, value in values.items())
    assert all(os.environ[key] == value for key, value in values.items())


def test_quit_waits_until_a_restart_can_bind_the_port(monkeypatch):
    service = client.Client()
    service.call = Mock(return_value={})
    free = Mock(side_effect=[False, False, True])
    monkeypatch.setattr(client, "_port_free", free)
    service.quit()
    service.call.assert_called_once_with("POST", "/api/quit")
    assert free.call_count == 3


@pytest.mark.skipif(os.name != "nt", reason="Windows venv launcher")
def test_service_waits_only_for_a_known_venv_launcher(monkeypatch):
    launcher = Mock()
    launcher.ppid.return_value = 12
    launcher.exe.return_value = client.sys.executable
    monkeypatch.setattr(psutil, "Process", Mock(return_value=launcher))
    monkeypatch.setattr(os, "getppid", lambda: 34)
    monkeypatch.setenv("CICVM_STARTED_BY", "12")
    assert cli._service_pid() == 34
    assert "CICVM_STARTED_BY" not in os.environ
    assert cli._service_pid() == os.getpid()
    monkeypatch.setenv("CICVM_STARTED_BY", "56")
    assert cli._service_pid() == os.getpid()
    launcher.exe.return_value = "other.exe"
    monkeypatch.setenv("CICVM_STARTED_BY", "12")
    assert cli._service_pid() == os.getpid()


def test_quit_waits_for_the_service_to_release_its_files(monkeypatch):
    service = client.Client()
    pid = os.getpid() + 1
    service.call = Mock(return_value={"pid": pid})
    process = Mock()
    monkeypatch.setattr(psutil, "Process", process)
    monkeypatch.setattr(client, "_port_free", lambda port: True)
    service.quit()
    process.assert_called_once_with(pid)
    timeout = process.return_value.wait.call_args.kwargs["timeout"]
    assert 0 < timeout <= client.STOP_TIMEOUT
    process.return_value.wait.side_effect = psutil.TimeoutExpired(timeout)
    with pytest.raises(TimeoutError, match="did not exit"):
        service.quit()
    process.return_value.wait.side_effect = psutil.NoSuchProcess(pid)
    service.quit()


@pytest.mark.parametrize("pid", [None, os.getpid(), False, -1, "1234", 2**65])
def test_embedded_service_does_not_wait_for_itself_or_an_invalid_pid(monkeypatch, pid):
    service = client.Client()
    service.call = Mock(return_value={"pid": pid})
    process = Mock()
    monkeypatch.setattr(psutil, "Process", process)
    monkeypatch.setattr(client, "_port_free", lambda port: True)
    service.quit()
    process.assert_not_called()


def test_quit_reports_a_port_that_does_not_close(monkeypatch):
    service = client.Client(port=12345)
    service.call = Mock(return_value={})
    monkeypatch.setattr(client, "_port_free", lambda port: False)
    monkeypatch.setattr(client, "STOP_TIMEOUT", 0)
    with pytest.raises(TimeoutError, match="12345"):
        service.quit()
