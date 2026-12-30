import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from conftest import LOCAL

from cicvm import cli, server
from cicvm.car import Trip
from cicvm.vm import FAULTS, VM, VMError, unfit_for_windows


def test_other_sites_are_refused(http):
    assert http.get("/api/vms").status_code == 200
    assert http.get("/api/vms", headers={"Origin": LOCAL}).status_code == 200
    assert http.get("/api/vms", headers={"Origin": "https://example.com"}).status_code == 403
    assert http.get("/api/vms", headers={"Host": "example.com"}).status_code == 403


@pytest.mark.parametrize("pid,reply", [(None, {}), (9876, {"pid": 9876})])
def test_quit_reports_only_the_process_of_a_standalone_service(app, pid, reply):
    from fastapi.testclient import TestClient

    notify = Mock(return_value=pid)
    service = server.create_app(app.state.fleet.paths, on_quit=notify)
    with TestClient(service, base_url=LOCAL) as client:
        assert client.post("/api/quit").json() == reply
    notify.assert_called_once_with()


def test_health_resolves_a_relative_service_home(http, app, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CICVM_HOME", "relative")
    monkeypatch.setattr(app.state.fleet, "paths", app.state.fleet.paths.locate())
    assert http.get("/api/health").json()["home"] == str(tmp_path / "relative")


def test_missing_setup_is_explained(http):
    assert len(http.get("/api/health").json()["problems"]) == 3
    reply = http.post("/api/vms/default/start", headers={"X-Agent": "bob"})
    assert reply.status_code == 503
    assert "engine not found" in reply.json()["error"]
    event, = http.get("/api/activity").json()
    assert (event["agent"], event["command"], event["state"]) == ("bob", "cicvm up", "failed")


def test_start_from_a_snapshot_has_its_own_route_and_activity(app, http, monkeypatch):
    def start(machine, *, snapshot):
        machine.loaded = snapshot
        machine.state = "ready"

    monkeypatch.setattr(VM, "start", start)
    response = http.post("/api/vms/red/snapshots/clean/start", headers={"X-Agent": "ana"})
    assert response.status_code == 200 and response.json()["snapshot"] == "clean"
    event, = http.get("/api/activity").json()
    assert (event["agent"], event["command"], event["state"]) == ("ana", "cicvm -n red up --snapshot clean", "done")


def test_snapshot_list_distinguishes_empty_from_unavailable(app, http, monkeypatch):
    route = "/api/vms/default/snapshots"
    response = http.get(route)
    assert response.status_code == 503
    assert "engine not found" in response.json()["error"]
    paths = app.state.fleet.paths
    paths.firmware.mkdir()
    for file in (paths.engine, paths.ifs, paths.flash):
        file.write_bytes(b"test")
    assert http.get(route).json() == {}
    folder = paths.snapshots()
    folder.mkdir(parents=True)
    (folder / "directory.snap").mkdir()
    (folder / "clean.snap").write_bytes(b"backup")
    assert list(http.get(route).json()) == ["clean"]

    def deny(self):
        raise PermissionError("backup drive offline")

    monkeypatch.setattr(type(folder), "iterdir", deny)
    response = http.get(route)
    assert response.status_code == 500
    assert "backup drive offline" in response.json()["error"]


@pytest.mark.parametrize("method, path, body, status", [
    ("GET", "/api/vms/none", None, 404),
    ("POST", "/api/vms/none/run", {"command": "ls"}, 404),
    ("POST", "/api/vms/Bad_Name/start", {}, 409),
    ("POST", "/api/vms/none/input", {"key": "horn"}, 422),
    ("POST", "/api/vms/none/run", {"command": "ls", "timeout": 0}, 422),
])
def test_errors(http, method, path, body, status):
    assert http.request(method, path, json=body).status_code == status


def test_a_stopped_vm_refuses_work(app, http):
    app.state.fleet.get("a", create=True)
    for path, body in (("run", {"command": "ls"}), ("input", {"key": "menu"}), ("usb", {"path": "."}),
                       ("push", {"source": ".", "target": "/tmp"}), ("pull", {"source": "/tmp", "target": "."}),
                       ("snapshots", {"name": "x"}), ("snapshots/x/restore", None)):
        reply = http.post(f"/api/vms/a/{path}", json=body)
        assert (reply.status_code, reply.json()["error"]) == (409, "a is not running"), path


def test_the_next_operation_resumes_a_paused_vm(app, http):
    vm, sent = app.state.fleet.get("a", create=True), []
    vm.state, vm._engine = "ready", SimpleNamespace(alive=True, monitor=sent.append, usage=dict, stop=lambda: None)
    vm.car = SimpleNamespace(turn=lambda steps: sent.append(steps), close=lambda: None, quiet=False, trip=Trip())
    vm._gps = vm.car
    vm._shell = None
    assert http.post("/api/vms/a/pause").status_code == 200
    assert http.get("/api/vms/a").json()["paused"] and vm.car.quiet
    http.post("/api/vms/a/input", json={"turn": 2})
    assert not http.get("/api/vms/a").json()["paused"] and not vm.car.quiet
    http.post("/api/vms/a/resume")
    assert sent == ["stop", "cont", 2]


def test_a_stopped_vm_does_not_come_back(app):
    vm = app.state.fleet.get("a", create=True)
    vm.stop()
    with pytest.raises(VMError, match="was stopped"):
        vm._launch()


def test_ready_is_reserved(app):
    vm = app.state.fleet.get("a", create=True)
    vm.state, vm._engine = "ready", SimpleNamespace(alive=True)
    with pytest.raises(VMError, match="choose another name"):
        vm.save("ready")


@pytest.mark.parametrize("text, ports", [("23", (0, 23)), ("2323:23", (2323, 23))])
def test_forwarded_ports(text, ports):
    assert cli.forward(text) == ports


@pytest.mark.parametrize("text", ["", "x", "23:", "70000", "1:2:3", "0"])
def test_wrong_ports(text):
    with pytest.raises(ValueError):
        cli.forward(text)


def test_stream_sends_status(http):
    with http.websocket_connect("/api/stream", headers={"Host": "127.0.0.1:7785"}) as socket:
        message = socket.receive_json()
    assert message == {"type": "status", "vms": [], "activity": []}


@pytest.mark.parametrize("compact", [False, True])
def test_stream_sends_changes_without_reading_idle_activity_each_frame(app, monkeypatch, compact):
    fleet = app.state.fleet
    reads = Mock(wraps=fleet.activity)
    monkeypatch.setattr(fleet, "activity", reads)
    monkeypatch.setattr(server, "STATUS_INTERVAL", 0)
    messages = []

    class Socket:
        async def send_json(self, message):
            messages.append(message)

        async def receive(self):
            if len(messages) == 5:
                return  # disconnect
            if len(messages) == 3:
                with fleet.record("red", "driver", "key menu"):
                    pass
            raise TimeoutError

    asyncio.run(server._stream(Socket(), fleet, "red", compact=compact))
    assert reads.call_count == 2
    assert messages[0]["activity"] == []
    assert messages[3]["activity"][0]["command"] == "key menu"
    assert all("vms" in message for message in messages)
    assert [i for i, message in enumerate(messages) if "activity" in message] == (
        [0, 3] if compact else list(range(5)))


def test_activity_snapshots_do_not_change_after_they_have_been_read(app):
    fleet = app.state.fleet
    with fleet.record("a", "driver", "turn 1"):
        start = fleet.activity_revision
        running = fleet.activity("a")
    assert fleet.activity_revision > start
    assert running[0]["state"] == "running"
    assert fleet.activity("a")[0]["state"] == "done"
    for k in range(15):
        with fleet.record("a" if k % 2 else "b", "driver", str(k)):
            pass
    assert [e["command"] for e in fleet.activity("a", limit=3)] == ["9", "11", "13"]


def test_stream_discards_a_picture_if_the_vm_restarts_while_encoding():
    resets, frames = [], []
    vm = SimpleNamespace(alive=True, run_id="first", console=Mock())
    vm.console.size.return_value = 0
    vm.console.read.return_value = ("", 0)
    vm.status = lambda: {"run_id": vm.run_id}
    fleet = Mock(activity_revision=0)
    fleet.get.return_value = vm
    fleet.list.return_value = [vm]
    fleet.activity.return_value = []

    def restart(frame):
        vm.run_id = "second"
        vm.display = Mock()
        vm.display.next_jpeg.return_value = (1, b"current")
        return 1, b"previous"

    vm.display = SimpleNamespace(next_jpeg=restart)

    class Socket:
        async def send_json(self, message):
            if message.get("reset"):
                resets.append(message["run_id"])

        async def send_bytes(self, data):
            frames.append(data)

        async def receive(self):
            return

    asyncio.run(server._stream(Socket(), fleet, "default"))
    assert resets == ["first", "second"]
    assert frames == [b"current"]
    vm.display.next_jpeg.assert_called_once_with(-1)


def test_activity_reports_results_together_and_keeps_a_concurrent_failure(app):
    fleet = app.state.fleet
    with fleet.record("a", "driver", "replay", part=True) as outer:
        outer["detail"] = "part one"
        assert fleet.activity("a")[0]["detail"] == ""
        with pytest.raises(VMError), fleet.record("a", "driver", "replay", part=True):
            raise VMError("part two failed")
    event, = fleet.activity("a")
    assert event["state"] == "failed"
    assert event["detail"] == "part two failed"
    assert event["ms"] is not None and outer["ms"] is not None


def test_every_command_parses():
    lines = ["up --cold", "-n two down", "sh ls -l /", "log -f -g Error -l 5", "wait READY --from 0 -t 5",
             "key menu push", "turn -3", "most 15:0C C04 01", "most 5:0 221",
             "car", "car --speed 50 --average-speed 40.5", "replay drive.log",
             "mirror 10.0.0.2 --port 80", "record 10.0.0.2 a.log --all",
             "usb plug . --usb0", "usb get a.txt -o b",
             "push a.txt /tmp", "pull /tmp/a.txt", "pull /tmp/a.txt b",
             "net plug -p 23 -p 8000:80", "net show", "phone plug --to 6000", "phone show",
             "changes", "test --quick", "snap load clean", "snap prune",
             "pause", "resume", "eeprom read 0x100 32", "eeprom arm", "warp on", "activity -a", "ui --tab"]
    for line in lines:
        assert callable(cli.parser().parse_args(line.split()).action)


@pytest.mark.parametrize("line", ["most 15 C04", "most 100:0 1", "most 1:1 1000", "most 1:1 1 0"])
def test_wrong_messages(line):
    with pytest.raises(SystemExit):
        cli.parser().parse_args(line.split())


def test_a_message_reaches_the_vm(app, http):
    vm, sent = app.state.fleet.get("a", create=True), []
    vm.most = lambda *message: sent.append(message)
    message = {"block": 0x15, "instance": 0x0C, "function": 0xC04, "data": "01"}
    assert http.post("/api/vms/a/most", json=message).status_code == 200
    assert http.post("/api/vms/a/most", json=message | {"data": "0"}).status_code == 422
    assert sent == [(0x15, 0x0C, 0xC04, b"\x01")]


def test_the_parts_of_a_command_make_one_entry(app, http):
    vm = app.state.fleet.get("a", create=True)
    vm.most = lambda *message: None
    message = {"block": 5, "instance": 0, "function": 0x221}
    for _ in range(3):
        http.post("/api/vms/a/most", json=message | {"part_of": "replay drive.log"})
    http.post("/api/vms/a/most", json=message)
    assert [e["command"] for e in http.get("/api/activity").json()] == \
        ["cicvm -n a replay drive.log", "cicvm -n a most 05:00 221"]


def test_the_trip_reaches_the_car(app, http):
    vm, sent = app.state.fleet.get("a", create=True), []
    vm.drive = lambda run_id=None, **values: sent.append(values) or values
    assert http.post("/api/vms/a/car", json={"speed": 50, "average_speed": 40.5}).json() == sent[0]
    assert http.post("/api/vms/a/car", json={"speed": -1}).status_code == 422
    assert sent == [{"speed": 50, "average_speed": 40.5}]


@pytest.mark.parametrize("route,body", [
    ("input", {"key": "menu"}), ("input", {"turn": -3}), ("input", {"volume": 2}), ("car", {"range": 124}),
    ("run", {"command": "echo hi"}),
])
def test_stale_controls_cannot_wake_a_new_vm_with_the_same_name(app, http, route, body):
    vm, sent = app.state.fleet.get("a", create=True), []
    vm.state, vm.run_id, vm.paused = "ready", "run-two", True
    vm._engine = SimpleNamespace(alive=True, monitor=sent.append, usage=dict, stop=lambda: None)
    vm.car = SimpleNamespace(quiet=True, trip=Trip(range=206), close=lambda: None)
    status = http.get("/api/vms/a").json()
    assert status["run_id"] == "run-two" and status["trip"]["range"] == 206
    assert http.post("/api/vms/a/car", json={}).json() == status["trip"]
    assert http.get("/api/activity").json() == []
    result = http.post(f"/api/vms/a/{route}", headers={"X-Cicvm-Run": "run-one"}, json=body)
    assert result.status_code == 409 and "restarted" in result.json()["error"]
    assert vm.paused and not sent
    vm.car.turn = sent.append
    result = http.post("/api/vms/a/input", headers={"X-Cicvm-Run": "run-two"}, json={"turn": 1})
    assert result.status_code == 200 and sent == ["cont", 1]


@pytest.mark.parametrize("faults", ["", "fail", "fail_next; drop", "fail_addr 0x100 0x1ff",
                                    "trunc 4", "fail_next => fail"])
def test_known_faults(faults):
    assert FAULTS.fullmatch(faults)


@pytest.mark.parametrize("faults", ["fial", "trunc", "fail_addr 1", "fail drop", "fail; ", "fail\nfail"])
def test_unknown_faults(faults):
    assert not FAULTS.fullmatch(faults)


@pytest.mark.parametrize("path", ["", "/", "..", "/tmp/..", "C:/Program Files/Git/mnt/a"])
def test_copies_name_a_path_of_the_cic(path):
    with pytest.raises(VMError):
        VM._guest_path(path)


@pytest.mark.parametrize("names, found", [
    (["a", "a/b", "a/c"], ""), (["a", "a/b:c"], "a/b:c"), (["a", "a/Readme", "a/README"], "a/README"),
])
def test_names_windows_cannot_hold(names, found):
    assert unfit_for_windows(names) == found


def test_the_parts_of_a_command_tell_a_failure(app):
    fleet = app.state.fleet
    with fleet.record("a", "bob", "replay x", part=True):
        pass
    with pytest.raises(VMError), fleet.record("a", "bob", "replay x", part=True):
        raise VMError("gone")
    event, = fleet.activity("a")
    assert (event["state"], event["detail"]) == ("failed", "gone")


def test_a_late_stop_spares_the_next_vm_of_that_name(app, monkeypatch):
    fleet = app.state.fleet
    old = fleet.get("a", create=True)

    def replaced():
        del fleet._vms["a"]
        fleet.get("a", create=True)

    monkeypatch.setattr(old, "stop", replaced)
    fleet.remove("a")
    assert fleet.get("a") is not old


def test_one_vm_that_does_not_stop_spares_no_other(app, monkeypatch):
    fleet, stopped = app.state.fleet, []
    first, second = (fleet.get(name, create=True) for name in "ab")
    monkeypatch.setattr(first, "stop", lambda: 1 / 0)
    monkeypatch.setattr(second, "stop", lambda: stopped.append("b"))
    with pytest.raises(ExceptionGroup):
        fleet.stop_all()
    assert stopped == ["b"]
    monkeypatch.undo()
