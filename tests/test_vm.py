import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, call

import pytest

from cicvm import vm as vm_module
from cicvm.guest import CommandTimeout
from cicvm.locks import SharedLock
from cicvm.paths import Paths
from cicvm.vm import EEPROM_SIZE, VMError, unfit_for_windows


@pytest.fixture
def running(app, monkeypatch):
    monkeypatch.setattr(Paths, "snapshots", lambda self: self.home / "snapshots")
    machine = app.state.fleet.get("a", create=True)
    machine.state = "ready"
    machine._engine = Mock(alive=True)
    machine._engine.monitor.return_value = ""
    machine._engine.usage.return_value = {}
    machine._shell = Mock()
    machine._gps = Mock()
    machine.car = Mock()
    machine.car.state = [1, 2]
    machine.video = Mock()
    machine.video.status.return_value = {}
    machine._adapters = 0
    return machine


def test_parallel_first_starts_share_one_boot(app, monkeypatch):
    machines = [app.state.fleet.get(name, create=True) for name in ("red", "blue", "green")]
    folder = machines[0].paths.home
    ready = folder / "ready.snap"
    monkeypatch.setattr(Paths, "snapshots", lambda self: folder)
    monkeypatch.setattr(Paths, "check", lambda self: None)
    waiting = threading.Barrier(len(machines))
    lock = threading.Lock()

    class Gate:
        def __enter__(self):
            waiting.wait(timeout=5)
            lock.acquire()

        def __exit__(self, *_):
            lock.release()

    monkeypatch.setattr(vm_module, "FIRST_BOOT", Gate())
    create = Mock(side_effect=lambda path: path.touch())
    for machine in machines:
        machine._create_ready = create
        machine._launch = Mock()
        machine._read_snapshot = Mock()
    with ThreadPoolExecutor(len(machines)) as pool:
        list(pool.map(lambda machine: machine.start(), machines))
    create.assert_called_once_with(ready)
    for machine in machines:
        machine._read_snapshot.assert_called_once_with(ready)
        assert machine.state == "ready"


def test_failed_snapshot_overwrite_preserves_previous_pair(running, monkeypatch):
    target = running._snapshot_file("clean")
    target.parent.mkdir(parents=True, exist_ok=True)
    metadata = target.with_suffix(".json")
    target.write_bytes(b"old engine state")
    metadata.write_text('{"car": [9]}')
    running._storage = Mock(return_value={"files": {}, "eeprom": "00"})

    def monitor(command):
        if command.startswith("cic_snap write "):
            Path(command.removeprefix("cic_snap write ")).write_bytes(b"new engine state")

    running._engine.monitor.checked.side_effect = monitor
    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_text", Mock(side_effect=OSError("disk full")))
        with pytest.raises(OSError, match="disk full"):
            running.save("clean")

    assert target.read_bytes() == b"old engine state"
    assert metadata.read_text() == '{"car": [9]}'


@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize("suffix", [".json", ".snap"])
def test_snapshot_replace_failure_never_mixes_generations(running, monkeypatch, existing, suffix):
    target = running._snapshot_file("clean")
    target.parent.mkdir(parents=True, exist_ok=True)
    metadata = target.with_suffix(".json")
    if existing:
        target.write_bytes(b"old engine state")
        metadata.write_text('{"car": [9]}')
    running._storage = Mock(return_value={"files": {}, "eeprom": "00"})

    def monitor(command):
        if command.startswith("cic_snap write "):
            Path(command.removeprefix("cic_snap write ")).write_bytes(b"new engine state")

    replace = Path.replace

    def fail_publish(src, dest):
        if dest == target.with_suffix(suffix) and src.name.endswith(".tmp"):
            raise PermissionError("locked file")
        return replace(src, dest)

    running._engine.monitor.checked.side_effect = monitor
    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_publish)
        with pytest.raises(PermissionError, match="locked file"):
            running.save("clean")
    if existing:
        assert target.read_bytes() == b"old engine state"
        assert metadata.read_text() == '{"car": [9]}'
    else:
        assert not target.exists() and not metadata.exists()
    assert running.loaded == ""
    running.save("clean")
    assert target.read_bytes() == b"new engine state"
    assert set(target.parent.iterdir()) == {target, metadata}


@pytest.mark.parametrize("bad", ['{"storage": {}}', 'null', '{"car": [9], "mtime_ns": 1}'])
def test_damaged_snapshot_is_rejected_before_engine_load(running, bad):
    target = running._snapshot_file("broken")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"snapshot")
    target.with_suffix(".json").write_text(bad)
    running.loaded = "clean"
    running._baseline = {"files": {}, "eeprom": "aa"}

    with pytest.raises(VMError, match="damaged"):
        running.restore("broken")

    running._engine.monitor.checked.assert_not_called()
    assert running.loaded == "clean"
    assert running.car.state == [1, 2]
    assert running._baseline == {"files": {}, "eeprom": "aa"}


def test_failed_save_keeps_previous_changes_baseline(running):
    previous = {"files": {}, "eeprom": "00"}
    running._baseline = previous
    running.loaded = "old"
    running._storage = Mock(return_value={"files": {}, "eeprom": "ff"})
    running._engine.monitor.checked.side_effect = [
        "",
        OSError("snapshot write failed"),
    ]

    with pytest.raises(OSError, match="snapshot write failed"):
        running.save("new")

    assert running._baseline == previous
    assert running.loaded == ""
    assert running.task == ""
    assert running.changes()["eeprom"]


def test_reboot_preserves_storage_and_trip_and_removes_snapshot(running):
    trip = {"speed": 42.0, "range": 180.0}
    eeprom = bytes(range(256)) * (EEPROM_SIZE // 256)
    running.car.drive.return_value._asdict.return_value = trip
    folder = running.paths.home / "run"
    flash, disk = folder / "a.flash", folder / "a.disk"
    snapshot = folder / "a.snap"
    new_car = Mock()

    def copy_storage(flash_path, disk_path):
        flash_path.write_bytes(b"flash contents")
        disk_path.write_bytes(b"disk contents")
        return eeprom

    def boot(disk_path, flash_path, chip):
        assert disk_path.read_bytes() == b"disk contents"
        assert flash_path.read_bytes() == b"flash contents"
        assert chip == eeprom
        assert running.state == "starting"

    def write_snapshot(path):
        path.write_bytes(b"temporary snapshot")
        path.with_suffix(".json").write_text("{}")

    def launch():
        running.car = new_car
        running._engine = Mock(alive=True)

    def read_snapshot(path):
        assert path.read_bytes() == b"temporary snapshot"
        running.loaded = path.stem

    running._copy_storage = Mock(side_effect=copy_storage)
    running._boot = Mock(side_effect=boot)
    running._write_snapshot = Mock(side_effect=write_snapshot)
    running._launch = Mock(side_effect=launch)
    running._read_snapshot = Mock(side_effect=read_snapshot)

    running.reboot()

    running._copy_storage.assert_called_once_with(flash, disk)
    running._boot.assert_called_once_with(disk, flash, eeprom)
    running._read_snapshot.assert_called_once_with(snapshot)
    new_car.drive.assert_called_once_with(**trip)
    assert (running.state, running.loaded) == ("ready", "")
    assert not any(p.exists() for p in (flash, disk, snapshot, snapshot.with_suffix(".json")))


@pytest.mark.parametrize("size", [1027, EEPROM_SIZE])
def test_eeprom_one_command_and_no_partial_overflow(running, size):
    data = bytes(i % 251 for i in range(size))
    address = EEPROM_SIZE - len(data)
    checked = running._engine.monitor.checked

    checked.return_value = f"cic_e2p: OK set {size}"
    running.eeprom_write(address, data)
    checked.assert_called_once_with(f"cic_e2p set {address:#x} {data.hex()}")

    checked.reset_mock()
    with pytest.raises(VMError, match="outside"):
        running.eeprom_write(address + 1, data)
    checked.assert_not_called()


def test_eeprom_short_write_is_reported(running):
    running._engine.monitor.checked.return_value = "cic_e2p: OK set 8"
    with pytest.raises(VMError, match="incomplete EEPROM write"):
        running.eeprom_write(0, bytes(16))


def test_fault_sequence_must_fit_the_engine_buffer(running):
    with pytest.raises(VMError, match="too many faults"):
        running.eeprom_faults("pass;" * 102 + "fail")
    running._engine.monitor.checked.assert_not_called()
    running.eeprom_faults("pass;" * 101 + "fail")


def test_failed_usb_mount_ejects_device_and_allows_retry(running, tmp_path, monkeypatch):
    image = tmp_path / "stick.img"
    image.write_bytes(b"image")
    monkeypatch.setattr(vm_module.time, "sleep", lambda _: None)
    running._paths = Mock(return_value=set())
    running._new_path = Mock(side_effect=[VMError("mount failed"), "/mnt/umass0"])

    with pytest.raises(VMError, match="mount failed"):
        running.plug(image)

    assert running.stick is None
    assert running._engine.monitor.call_args_list[-2:] == [
        call("device_del stick1"),
        call("drive_del stick1-image"),
    ]
    assert running.plug(image) == "/mnt/umass0"
    assert running._stick == "stick2"


def test_network_info_failure_detaches_adapter(running, monkeypatch):
    monkeypatch.setattr(vm_module.time, "sleep", lambda _: None)
    running._interfaces = Mock(side_effect=[set(), {"en0"}])
    running._shell.run.return_value = ("", 0)

    def monitor(command):
        if command == "info usernet":
            raise OSError("monitor unavailable")
        return ""

    running._engine.monitor.side_effect = monitor
    with pytest.raises(OSError, match="monitor unavailable"):
        running.connect([(0, 8080)])

    assert running.network is None
    assert running._engine.monitor.call_args_list[-2:] == [
        call("device_del nic1"),
        call("netdev_del net1"),
    ]


def test_command_timeout_returns_partial_output_and_failed_activity(running, http):
    timeout = CommandTimeout("slow", "first line\n", 0.1)
    running._shell.run.side_effect = timeout

    reply = http.post("/api/vms/a/run", json={"command": "slow", "timeout": 2})

    assert reply.status_code == 504
    assert reply.json() == {"error": str(timeout), "output": "first line\n"}
    running._shell.run.assert_called_once_with("slow", 2)
    event, = http.get("/api/activity").json()
    assert event["state"] == "failed"
    assert event["command"] == "cicvm -n a sh slow"
    assert running.task == ""


def test_readers_share_and_a_writer_waits():
    lock, order = SharedLock(), []

    def write():
        with lock:
            order.append("write")

    with lock.shared(), lock.shared():
        writer = threading.Thread(target=write)
        writer.start()
        writer.join(0.05)
        order.append("read")
    writer.join(5)
    assert order == ["read", "write"]


@pytest.mark.parametrize("name", ["dir/report.", "dir/report ", "logs/NUL.txt", "aux/data", "COM1"])
def test_names_windows_changes(name):
    assert unfit_for_windows(["dir/report", name]) == name


@pytest.mark.parametrize("name", ["console", "a/b.c", ".profile", "com10", "nullable.txt"])
def test_names_windows_keeps(name):
    assert unfit_for_windows([name]) == ""
