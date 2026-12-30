import json
import os
import shutil
import struct
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, call

import pytest

from cicvm import vm as vm_module
from cicvm.engine import EngineError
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
    machine.car.state = [4096, 2, 72, True, [0, 500, 7.5, 50], 0, [[5, 0, 544, "00"]]]
    machine.video = Mock()
    machine.video.status.return_value = {}
    machine._adapters = 0
    return machine


def test_direct_start_reads_only_the_requested_snapshot(app, monkeypatch):
    machine = app.state.fleet.get("test", create=True)
    monkeypatch.setattr(Paths, "snapshots", lambda self: self.home)
    monkeypatch.setattr(Paths, "check", lambda self: None)
    file = machine.paths.home / "custom.snap"
    file.touch()
    machine._launch = Mock()
    machine._read_snapshot = Mock()
    machine._create_ready = Mock(side_effect=AssertionError("unexpected cold boot"))
    machine.start(snapshot="custom")
    machine._launch.assert_called_once_with()
    machine._read_snapshot.assert_called_once_with(file)
    assert machine.state == "ready" and not (file.parent / "ready.snap").exists()


def test_screenshot_refuses_a_picture_from_an_old_display(running, http):
    def replace():
        running.display = Mock()
        return 1, b"previous"

    running.display = Mock()
    running.display.png_frame.side_effect = replace
    assert http.get("/api/vms/a/screen.png").status_code == 409
    running.display.png_frame.return_value = (1, b"current")
    assert http.get("/api/vms/a/screen.png").content == b"current"


def test_screenshot_etag_only_skips_the_same_frame_from_the_same_run(running, http):
    url = "/api/vms/a/screen.png"
    running.run_id = "first"
    running.display = Mock()
    running.display.png_frame.return_value = (42, b"frame")
    response = http.get(url)
    tag = response.headers["etag"]
    assert response.content == b"frame"
    assert response.headers["cache-control"] == "no-store"
    for candidate in (tag, f'"other", W/{tag}', "*"):
        unchanged = http.get(url, headers={"If-None-Match": candidate})
        assert unchanged.status_code == 304 and unchanged.content == b""
        assert unchanged.headers["etag"] == tag
    running.run_id = "second"
    restarted = http.get(url, headers={"If-None-Match": tag})
    assert restarted.status_code == 200 and restarted.headers["etag"] != tag
    running.display.png_frame.return_value = (43, b"new")
    changed = http.get(url, headers={"If-None-Match": restarted.headers["etag"]})
    assert changed.content == b"new" and changed.headers["etag"] != restarted.headers["etag"]


@pytest.mark.parametrize("name", ["missing", "nul", ""])
def test_bad_start_snapshot_never_falls_back_to_ready_or_boot(app, monkeypatch, name):
    machine = app.state.fleet.get("test", create=True)
    monkeypatch.setattr(Paths, "snapshots", lambda self: self.home)
    monkeypatch.setattr(Paths, "check", lambda self: None)
    machine._launch = Mock(side_effect=AssertionError("launched an engine"))
    machine._create_ready = Mock(side_effect=AssertionError("unexpected cold boot"))
    with pytest.raises(VMError, match="snapshot"):
        machine.start(snapshot=name)
    assert not machine.alive and machine.state == "failed"


def test_direct_start_does_not_interrupt_a_running_vm(running):
    with pytest.raises(VMError, match="already running"):
        running.start(snapshot="other")
    assert running.state == "ready" and running.alive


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


@pytest.mark.parametrize("bad", ['{"storage": {}}', 'null', '{"car": [9], "mtime_ns": 1}', '{"car": [9]}'])
def test_damaged_snapshot_is_rejected_before_engine_load(running, bad):
    running._open_shell = Mock()
    target = running._snapshot_file("broken")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"snapshot")
    target.with_suffix(".json").write_text(bad)
    running.loaded = "clean"
    car = running.car.state
    running._baseline = {"files": {}, "eeprom": "aa"}

    with pytest.raises(VMError, match="damaged"):
        running.restore("broken")

    running._engine.monitor.checked.assert_not_called()
    assert running.loaded == "clean"
    assert running.car.state == car
    assert running._baseline == {"files": {}, "eeprom": "aa"}


@pytest.fixture
def saved(running):
    running._storage = Mock(return_value={"files": {}, "eeprom": bytes(EEPROM_SIZE).hex()})

    def monitor(command):
        if command.startswith("cic_snap write "):
            payload = struct.pack("<8sQI64sIII", b"CICSNAP2", 0, 1, b"ram", 1, 1, 1) + bytes(4096)
            Path(command.removeprefix("cic_snap write ")).write_bytes(payload)

    running._engine.monitor.checked.side_effect = monitor
    running._open_shell = Mock()
    running.save("original")
    running._engine.monitor.checked.reset_mock()
    return running._snapshot_file("original")


def test_snapshot_survives_copy_without_timestamps(saved, running):
    copy = running._snapshot_file("copied")
    for suffix in (".snap", ".json"):
        shutil.copyfile(saved.with_suffix(suffix), copy.with_suffix(suffix))
    os.utime(copy, (100, 100))
    running.restore("copied")
    assert running.loaded == "copied"
    running._engine.monitor.checked.assert_called_once_with(f"cic_snap read {copy.as_posix()}")


@pytest.mark.parametrize("change", ["car", "storage", "payload", "cut"])
def test_snapshot_damage_detected_before_loading_even_with_matching_date(saved, running, change):
    stamp = saved.stat().st_mtime_ns
    metadata = saved.with_suffix(".json")
    if change in ("car", "storage"):
        state = json.loads(metadata.read_text())
        if change == "car":
            state["car"][0] += 1
        else:
            state["storage"]["files"]["/tmp/x"] = "changed"
        metadata.write_text(json.dumps(state))
    else:
        data = saved.read_bytes()
        saved.write_bytes(data[:-1] + (b"x" if change == "payload" else b""))
        os.utime(saved, ns=(stamp, stamp))
    running.loaded = "other"
    with pytest.raises(VMError, match="damaged"):
        running.restore("original")
    running._engine.monitor.checked.assert_not_called()
    assert running.loaded == "other"


def test_in_memory_restore_rechecks_replaced_metadata(saved, running):
    saved.with_suffix(".json").write_text("null")
    with pytest.raises(VMError, match="damaged"):
        running.restore("original")
    running._engine.monitor.checked.assert_not_called()


def test_snapshot_left_between_metadata_and_payload_replacement(saved, running):
    metadata = saved.with_suffix(".json")
    metadata.replace(saved.with_suffix(".json.bak"))
    running.loaded = ""
    assert running.verify_snapshot("original")["backup"]
    running.restore("original")
    assert running.loaded == "original"
    running.delete_snapshot("original")
    assert not list(saved.parent.iterdir())


def test_second_failed_overwrite_keeps_the_only_matching_backup(saved, running, monkeypatch):
    metadata = saved.with_suffix(".json")
    previous = metadata.read_bytes()
    metadata.replace(saved.with_suffix(".json.bak"))
    metadata.write_text("null")
    replace = Path.replace

    def fail_publish(src, dest):
        if dest == saved:
            raise PermissionError("locked file")
        return replace(src, dest)

    monkeypatch.setattr(Path, "replace", fail_publish)
    with pytest.raises(PermissionError, match="locked file"):
        running.save("original")
    assert metadata.read_bytes() == previous
    assert not running.verify_snapshot("original")["backup"]


def test_verify_checks_metadata_and_payload_without_touching_the_vm(saved, running, http):
    running.paused = True
    route = "/api/vms/a/snapshots/original/verify"
    result = http.get(route)
    assert result.status_code == 200
    assert result.json()["sha256"] == json.loads(saved.with_suffix(".json").read_text())["sha256"]
    saved.write_bytes(saved.read_bytes()[:-1])
    damaged = http.get(route)
    assert damaged.status_code == 409
    assert "checksum" in damaged.json()["error"]
    assert running.paused
    running._engine.monitor.assert_not_called()
    running._engine.monitor.checked.assert_not_called()


def test_legacy_snapshot_without_checksum_still_checks_file_length(saved, running):
    metadata = saved.with_suffix(".json")
    state = json.loads(metadata.read_text())
    del state["sha256"], state["mtime_ns"]
    metadata.write_text(json.dumps(state))
    assert running.verify_snapshot("original")["sha256"] is None
    saved.write_bytes(saved.read_bytes()[:-1])
    with pytest.raises(VMError, match="wrong snapshot size"):
        running.verify_snapshot("original")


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
    running.car.trip._asdict.return_value = trip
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
    running._engine.monitor.assert_called_with("device_del stick1")
    assert running.plug(image) == "/mnt/umass0"
    assert running._stick == "stick2"


def test_a_rejected_image_never_waits_for_a_mount(running, tmp_path):
    image = tmp_path / "usb image.img"
    image.write_bytes(b"image")
    running._paths = Mock(return_value=set())
    running._new_path = Mock()
    running._engine.monitor.add_drive.side_effect = EngineError("cannot open image")
    with pytest.raises(EngineError, match="cannot open"):
        running.plug(image)
    running._new_path.assert_not_called()
    running._engine.monitor.assert_not_called()
    assert running.stick is None


def test_failed_folder_mount_keeps_the_last_usb_results(running, tmp_path, monkeypatch):
    source = tmp_path / "input"
    source.mkdir()
    running.rundir.mkdir(parents=True, exist_ok=True)
    running._paths = Mock(return_value=set())
    running._shell.run.return_value = "", 0
    running._new_path = Mock(side_effect=["/mnt/umass0", VMError("mount failed")])
    monkeypatch.setattr(vm_module.fat, "build", lambda folder, image: image.write_bytes(b"fresh"))
    running.plug(source)
    running.unplug()
    running.last_image.write_bytes(b"installation results")
    with pytest.raises(VMError, match="mount failed"):
        running.plug(source)
    assert running.last_image.read_bytes() == b"installation results"
    assert running.stick is None


def test_device_failure_releases_the_image(running, tmp_path):
    image = tmp_path / "usb.img"
    image.write_bytes(b"image")
    running._paths = Mock(return_value=set())
    running._engine.monitor.side_effect = ["Error: no free USB port", ""]
    with pytest.raises(VMError, match="no free USB port"):
        running.plug(image)
    running._engine.monitor.add_drive.assert_called_once_with("stick1-image", image.resolve())
    running._engine.monitor.assert_called_with("drive_del stick1-image")
    assert running.stick is None


def test_failed_usb0_link_unmounts_and_ejects_the_stick(running, tmp_path):
    image = tmp_path / "usb.img"
    image.write_bytes(b"image")
    running._paths = Mock(return_value=set())
    running._new_path = Mock(return_value="/mnt/umass0")
    running._sh = Mock()
    running._shell.run.return_value = "/fs/usb0 is in use", 1
    with pytest.raises(VMError, match="usb0 is in use"):
        running.plug(image, usb0=True)
    running._sh.assert_called_with("umount /mnt/umass0")
    running._engine.monitor.assert_called_with("device_del stick1")
    assert running.stick is None


@pytest.mark.parametrize("linked", [False, True])
def test_unplug_checks_only_its_own_usb0_link(running, linked, tmp_path):
    image = tmp_path / "usb.img"
    image.write_bytes(b"image")
    running._new_path = Mock(return_value="/mnt/umass0")
    running._paths = Mock(return_value=set())
    running._shell.run.return_value = "", 0
    running.plug(image, usb0=linked)
    running._shell.run.reset_mock()
    running.unplug()
    commands = [c.args[0] for c in running._shell.run.call_args_list]
    assert commands[0] == "cd /; sync; umount /mnt/umass0"
    assert any("rm -f /fs/usb0" in cmd and "/mnt/umass0" in cmd for cmd in commands) == linked
    assert running.last_image == image.resolve() and running.stick is None


def test_eject_waits_only_until_qnx_sees_the_removal(running, monkeypatch):
    sleep = Mock()
    monkeypatch.setattr(vm_module.time, "sleep", sleep)
    running._paths = Mock(side_effect=[{"stick", "other"}, {"other"}])
    running._eject("stick1", {"stick", "other"})
    assert running._paths.call_count == 2
    sleep.assert_called_once_with(0.05)
    running._engine.monitor.assert_called_once_with("device_del stick1")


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
