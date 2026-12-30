import json
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image

from cicvm import cli
from cicvm.client import ApiError, Client


@pytest.fixture
def vm(monkeypatch):
    calls = []
    monkeypatch.setattr(Client, "ensure_service", lambda self: None)
    monkeypatch.setattr(Client, "status", lambda self: {"log": 100})
    monkeypatch.setattr(Client, "log", Mock(side_effect=AssertionError("play downloaded the log")))
    monkeypatch.setattr(Client, "press", lambda self, key, hold=0.1: calls.append(key))
    monkeypatch.setattr(Client, "wait", lambda self, pattern, start, timeout: calls.append((pattern, start))
                        or ((None, start) if pattern == "never" else ("line", start + 50)))
    return SimpleNamespace(calls=calls)


def play(tmp_path, text: str) -> int:
    script = tmp_path / "script"
    script.write_text(text, encoding="utf-8")
    return cli.main(["play", str(script)])


def test_cli_supports_embedded_callers_capturing_json_in_memory(vm, tmp_path):
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        assert cli.main(["--json", "play", str(tmp_path / "missing"), "--check"]) == cli.FAILED
    assert json.loads(out.getvalue())["status"] == cli.FAILED
    assert "missing" in err.getvalue()


def test_a_script_waits_from_where_the_last_wait_ended(vm, tmp_path):
    assert play(tmp_path, "# a comment\nkey menu\nwait 'a b' -t 5\n\nsleep 0\nwait c\n") == 0
    assert vm.calls == ["menu", ("a b", 100), ("c", 150)]


def test_up_from_a_snapshot_never_replaces_a_live_vm_or_wakes_it(vm, monkeypatch, capsys):
    monkeypatch.setattr(Client, "list", lambda self: [{"name": self.vm, "state": "ready", "paused": True}])
    monkeypatch.setattr(Client, "resume", lambda self: vm.calls.append("resume"))
    monkeypatch.setattr(Client, "start", lambda self, **kw: vm.calls.append(kw))
    assert cli.main(["up", "--snapshot", "clean"]) == cli.FAILED
    assert "snap load" in capsys.readouterr().err and not vm.calls
    monkeypatch.setattr(Client, "list", lambda self: [])
    assert cli.main(["up", "--snapshot", "clean"]) == 0
    assert vm.calls == [{"snapshot": "clean"}]


def test_cold_and_named_start_are_exclusive(vm):
    with pytest.raises(SystemExit) as exc:
        cli.main(["up", "--cold", "--snapshot", "clean"])
    assert exc.value.code == 2 and not vm.calls


def test_play_routes_each_step_to_its_own_vm_and_agent(vm, tmp_path, monkeypatch):
    script = tmp_path / "commands"
    script.write_text("key menu\n-n right --agent helper key push\n--vm right key back\nkey up")
    monkeypatch.setattr(Client, "press", lambda self, key, hold: vm.calls.append((self.vm, self.agent, key)))
    assert cli.main(["-n", "left", "--agent", "lead", "play", str(script)]) == 0
    assert vm.calls == [("left", "lead", "menu"), ("right", "helper", "push"),
                        ("right", "lead", "back"), ("left", "lead", "up")]


def test_each_vm_has_an_independent_log_cursor_before_any_key_is_sent(vm, tmp_path, monkeypatch):
    def status(self):
        assert not vm.calls
        return {"log": {"red": 100, "blue": 900}[self.vm]}

    def wait(self, pattern, start, timeout):
        vm.calls.append((self.vm, start))
        return "line", start + 5

    monkeypatch.setattr(Client, "status", status)
    monkeypatch.setattr(Client, "wait", wait)
    monkeypatch.setattr(Client, "reboot", lambda self: vm.calls.append(self.vm))
    text = ("-n blue key push\n-n red wait first\n-n blue wait ready\n-n red reboot\n"
            "-n blue --agent next wait second\n-n red wait ready\n")
    assert play(tmp_path, text) == 0
    assert vm.calls == ["push", ("red", 100), ("blue", 900), "red", ("blue", 905), ("red", 0)]


def test_check_reads_stdin_and_never_starts_the_service(vm, monkeypatch, capsys):
    monkeypatch.setattr(Client, "ensure_service", Mock(side_effect=AssertionError("started the service")))
    monkeypatch.setattr(cli.sys, "stdin", StringIO("\ufeff# example\nkey up\nsleep 0\n-n two wait ok\n"))
    assert cli.main(["-n", "one", "--json", "play", "--check", "-"]) == 0
    assert json.loads(capsys.readouterr().out) == {"steps": 3, "vms": ["one", "two"]}
    assert not vm.calls


@pytest.mark.parametrize("line", [
    "-n Bad_Name key back", "wait '[broken'", "log -g '('", "key back --hold nan", "key menu --hold 0",
    "turn 201", "volume -65", "wait done -t 901", "sh -t 0 echo", "video -t inf", "car --speed -1",
    "car --range 4001", "car --average-speed nan", "car --consumption 100", "most 15:0c c04 " + "aa" * 239,
    "--agent " + "x" * 41 + " key menu", "--agent \u03bb key back", "snap save READY", "snap load con",
    "snap rm ../broken",
    "eeprom read 8191 2", "eeprom write 0x2000 ff", "eeprom write 0 zz", "eeprom arm typo",
    "record here file --port 0", "mirror somewhere --port 65536",
])
def test_bad_script_does_not_even_start_a_service(vm, tmp_path, monkeypatch, line):
    monkeypatch.setattr(Client, "ensure_service", Mock(side_effect=AssertionError("started the service")))
    assert play(tmp_path, f"key menu\n{line}") == cli.FAILED
    assert not vm.calls


def test_script_allows_boundary_values_inclusive(vm, tmp_path, capsys):
    p = tmp_path / "bounds"
    p.write_text("turn -200\nvolume 64\ncar --speed 0 --average-speed 400 --range 4000 --consumption 99\n"
                 "sh -t 900 echo\nwait ready -t 0.01\nkey menu --hold 10\nmost 15:0c c04 " + "ab" * 238)
    assert cli.main(["play", "--check", str(p)]) == 0
    assert "7 steps checked" in capsys.readouterr().out
    assert not vm.calls


@pytest.mark.parametrize("value", ["not-a-port", "0", "-1", "65536"])
def test_invalid_service_port_has_a_clear_error_but_offline_checks_still_work(vm, monkeypatch, capsys, value):
    monkeypatch.setenv("CICVM_PORT", value)
    assert cli.main(["key", "menu"]) == cli.FAILED
    assert "CICVM_PORT" in capsys.readouterr().err
    monkeypatch.setattr(cli.sys, "stdin", StringIO("key back"))
    assert cli.main(["play", "--check", "-"]) == 0
    assert not vm.calls


def test_script_and_shell_cannot_both_read_standard_input(vm, monkeypatch, capsys):
    monkeypatch.setattr(cli.sys, "stdin", StringIO("key back\nsh"))
    assert cli.main(["play", "-"]) == cli.FAILED
    assert "sh needs a command" in capsys.readouterr().err
    assert not vm.calls


def test_a_script_stops_at_the_first_failure(vm, tmp_path):
    assert play(tmp_path, "wait never\nkey menu\n") == cli.NO_MATCH
    assert vm.calls == [("never", 100)]


def test_play_reports_the_vm_and_line_and_preserves_a_guest_exit_code(vm, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(Client, "run", lambda self, command, timeout: ("failed\n", 17))
    assert play(tmp_path, "# setup\n\n-n other sh 'exit 17'\nkey back") == 17
    assert "script:3: other exited with status 17" in capsys.readouterr().err
    assert not vm.calls


def test_play_preserves_the_original_api_failure(vm, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(Client, "press", Mock(side_effect=ApiError(409, {"error": "VM is busy"})))
    assert play(tmp_path, "# setup\n-n small key back\n") == cli.FAILED
    err = capsys.readouterr().err
    assert "script:2: small failed" in err and "VM is busy" in err


def test_report_records_completed_steps_without_guest_commands_or_output(vm, tmp_path, monkeypatch, capsys):
    p, report = tmp_path / "example", tmp_path / "steps.jsonl"
    p.write_text("# comment\nkey menu\nsleep 0\n-n two --agent other sh 'echo secret'\nkey back")

    def fail(self, command, timeout):
        assert len(report.read_text().splitlines()) == 2  # available before completion
        return "private output\n", 19

    monkeypatch.setattr(Client, "run", fail)
    assert cli.main(["--json", "-n", "one", "play", str(p), "--report", str(report)]) == 19
    assert json.loads(capsys.readouterr().out) == {"output": "private output\n", "status": 19}
    contents = report.read_text("utf-8")
    assert "secret" not in contents and "private" not in contents
    rows = [json.loads(line) for line in contents.splitlines()]
    assert [(r["line"], r["command"], r["vm"], r["status"]) for r in rows] == [
        (2, "key", "one", 0), (3, "sleep", None, 0), (4, "sh", "two", 19)]
    assert rows[-1]["agent"] == "other" and all(r["ms"] >= 0 for r in rows)
    assert vm.calls == ["menu"]


def test_report_notes_api_errors_even_if_the_script_raises(vm, tmp_path, monkeypatch):
    p, report = tmp_path / "example", tmp_path / "steps.jsonl"
    p.write_text("snap load test\nkey menu")
    monkeypatch.setattr(Client, "restore", Mock(side_effect=ApiError(409, {"error": "no snapshot"})))
    assert cli.main(["play", "--report", str(report), str(p)]) == cli.FAILED
    row = json.loads(report.read_text())
    assert row["command"] == "snap load" and row["status"] == cli.FAILED
    assert not vm.calls


def test_failure_files_are_taken_on_the_failing_vm_only(vm, tmp_path, monkeypatch, capsys):
    p = tmp_path / "commands"
    p.write_text("key menu\n-n blue wait never -t 1\nkey back")
    captures = []

    def save(self, directory, label):
        captures.append((self.vm, directory, label))
        return tmp_path / "example"

    monkeypatch.setattr(Client, "capture", save)
    assert cli.main(["play", str(p), "--on-failure", "out"]) == cli.NO_MATCH
    assert captures == [("blue", "out", "line 2 wait (status 1)")]
    assert "failure files in" in capsys.readouterr().err
    assert vm.calls == ["menu", ("never", 100)]


def test_capture_errors_do_not_mask_a_failure(vm, tmp_path, monkeypatch, capsys):
    p = tmp_path / "commands"
    p.write_text("sh 'exit 9'")
    monkeypatch.setattr(Client, "run", lambda *args: ("", 9))
    monkeypatch.setattr(Client, "capture", Mock(side_effect=OSError("disk full")))
    assert cli.main(["play", str(p), "--on-failure", "out"]) == 9
    err = capsys.readouterr().err
    assert "disk full" in err and "exited with status 9" in err


@pytest.mark.parametrize("available", [True, False])
def test_capture_command_exposes_partial_results(vm, tmp_path, monkeypatch, capsys, available):
    monkeypatch.setattr(Client, "log", lambda self, start: ("ok", 2))
    reply = Mock(return_value=b"png") if available else Mock(side_effect=ApiError(409, {"error": "no display"}))
    monkeypatch.setattr(Client, "screenshot", reply)
    status = cli.main(["--json", "capture", str(tmp_path)])
    assert status == (0 if available else cli.FAILED)
    result = json.loads(capsys.readouterr().out)
    assert result["directory"] == str(next(tmp_path.iterdir()))
    assert result["errors"] == ({} if available else {"screen": "no display"})


def test_report_never_overwrites_a_file_or_runs_a_bad_script(vm, tmp_path, monkeypatch):
    monkeypatch.setattr(Client, "ensure_service", Mock(side_effect=AssertionError("started the service")))
    p, report = tmp_path / "commands", tmp_path / "steps.jsonl"
    p.write_text("key menu\nkey missing")
    assert cli.main(["play", str(p), "--report", str(report)]) == cli.FAILED
    assert not report.exists()
    p.write_text("key menu")
    assert cli.main(["play", str(p), "--report", str(p)]) == cli.FAILED
    assert p.read_text() == "key menu"
    assert not vm.calls


def test_json_does_not_mix_guest_output_and_errors(vm, monkeypatch, capsys):
    failure = ApiError(502, {"error": "shell timeout", "output": "line\nmore\n"})
    monkeypatch.setattr(Client, "run", Mock(side_effect=failure))
    assert cli.main(["--json", "sh", "test"]) == cli.FAILED
    result = capsys.readouterr()
    assert json.loads(result.out) == {"error": "shell timeout", "http_status": 502,
                                      "output": "line\nmore\n", "status": cli.FAILED}
    assert "shell timeout" in result.err


@pytest.mark.parametrize("line", ["key --help", "--version", "wait '[broken'", "key missing"])
def test_invalid_script_check_emits_one_json_error(vm, monkeypatch, capsys, line):
    monkeypatch.setattr(cli.sys, "stdin", StringIO(f"# test\n{line}\n"))
    assert cli.main(["--json", "play", "--check", "-"]) == cli.FAILED
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == cli.FAILED and "-:2:" in result["error"]
    assert not vm.calls


def test_explicit_wait_position_advances_only_that_vm(vm, tmp_path):
    assert play(tmp_path, "-n red wait first --from 5\n-n blue wait normal\n-n red wait second") == 0
    assert vm.calls == [("first", 5), ("normal", 100), ("second", 55)]


def test_play_can_start_a_new_vm_and_wait_from_byte_zero(vm, tmp_path, monkeypatch):
    monkeypatch.setattr(Client, "status", Mock(side_effect=ApiError(404, {})))
    monkeypatch.setattr(Client, "list", lambda self: [])
    monkeypatch.setattr(Client, "start", lambda self, cold: vm.calls.append("up"))
    assert play(tmp_path, "up\nwait 'ready'\n") == 0
    assert vm.calls == ["up", ("ready", 0)]


def test_play_resets_the_offset_when_reboot_replaces_the_log(vm, tmp_path, monkeypatch):
    monkeypatch.setattr(Client, "reboot", lambda self: vm.calls.append("reboot"))
    assert play(tmp_path, "wait first\nreboot\nwait second\n") == 0
    assert vm.calls == [("first", 100), "reboot", ("second", 0)]


@pytest.mark.parametrize("line", ["key nothing", "sleep", "sleep long", "sleep 3 extra", "play other", "wait 'open"])
def test_a_wrong_script_does_nothing(vm, tmp_path, capsys, line):
    assert play(tmp_path, f"key menu\n{line}\n") == cli.FAILED
    assert not vm.calls
    assert f"script:2: {line}" in capsys.readouterr().err


def test_expect_compares_a_region(vm, tmp_path, monkeypatch):
    shown, wanted = Image.new("RGB", (8, 4)), Image.new("RGB", (8, 4))
    shown.putpixel((0, 0), (0, 9, 0))
    for name, image in (("shown.png", shown), ("wanted.png", wanted)):
        image.save(tmp_path / name)
    data = (tmp_path / "shown.png").read_bytes()
    monkeypatch.setattr(Client, "screenshot_if_changed", lambda self, etag: (data, None))
    command = ["expect", str(tmp_path / "wanted.png"), "-t", "0"]
    assert cli.main(command) == cli.NO_MATCH
    assert cli.main([*command, "--tolerance", "9"]) == 0
    assert cli.main([*command, "--region", "1,0,7,4"]) == 0


@pytest.mark.parametrize("changes", [False, True])
def test_expect_reuses_the_last_comparison_until_a_new_frame_arrives(vm, tmp_path, monkeypatch, capsys, changes):
    shown, wanted = tmp_path / "shown.png", tmp_path / "wanted.png"
    Image.new("RGB", (4, 4), (0, 9, 0)).save(shown)
    Image.new("RGB", (4, 4)).save(wanted)
    replies = [(shown.read_bytes(), "one"), (None, "one"), (wanted.read_bytes(), "two") if changes else (None, "one")]
    fetch = Mock(side_effect=replies)
    monkeypatch.setattr(Client, "screenshot_if_changed", fetch)
    monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=Mock(side_effect=[0, 1, 2, 4]), sleep=Mock()))
    assert cli.main(["--json", "expect", str(wanted), "-t", "3"]) == (0 if changes else cli.NO_MATCH)
    assert [args[0][0] for args in fetch.call_args_list] == [None, "one", "one"]
    assert json.loads(capsys.readouterr().out) == {"found": changes, "difference": 0 if changes else 9}


@pytest.mark.parametrize("region", ["8,0,1,1", "0,4,1,1", "7,3,2,2"])
def test_expect_rejects_pixels_outside_either_picture(vm, tmp_path, monkeypatch, capsys, region):
    shown, wanted = tmp_path / "shown.png", tmp_path / "wanted.png"
    Image.new("RGB", (8, 4)).save(shown)
    Image.new("RGB", (10, 5)).save(wanted)
    monkeypatch.setattr(Client, "screenshot_if_changed", lambda self, etag: (shown.read_bytes(), None))
    assert cli.main(["expect", str(wanted), "--region", region, "-t", "0"]) == cli.FAILED
    assert "outside the 8x4 picture" in capsys.readouterr().err


def test_install_unplugs_the_stick_of_a_failed_script(vm, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(Client, "plug", lambda self, path, usb0: vm.calls.append("plug") or {"mount": "/mnt/u"})
    monkeypatch.setattr(Client, "run", lambda self, command, timeout: vm.calls.append(command) or ("no space\n", 3))
    monkeypatch.setattr(Client, "unplug", lambda self: vm.calls.append("unplug"))
    monkeypatch.setattr(Client, "changes", lambda self: {"added": ["/a"], "changed": [], "removed": [], "eeprom": []})
    assert cli.main(["install", str(tmp_path)]) == cli.FAILED
    assert not vm.calls
    (tmp_path / "install.sh").touch()
    assert cli.main(["install", str(tmp_path)]) == 3
    assert vm.calls == ["plug", "ksh /mnt/u/install.sh /fs/usb0", "unplug"]
    assert capsys.readouterr().out == "no space\n+ /a\n"


def test_verify_explains_the_legacy_check(vm, monkeypatch, capsys):
    monkeypatch.setattr(Client, "verify_snapshot", lambda self, name: {"name": name, "sha256": None, "backup": True})
    assert cli.main(["snap", "verify", "old"]) == 0
    result = capsys.readouterr().out
    assert "without a checksum" in result and "backup metadata" in result
    assert not vm.calls


def test_verify_all_continues_after_an_error(vm, monkeypatch, capsys):
    def verify(self, name):
        vm.calls.append(name)
        if name == "bad":
            raise ApiError(400, {"error": "checksum mismatch"})
        return {"name": name, "sha256": "abc", "backup": False}

    monkeypatch.setattr(Client, "snapshots", lambda self: {"bad": {}, "clean": {}})
    monkeypatch.setattr(Client, "verify_snapshot", verify)
    assert cli.main(["--json", "snap", "verify", "--all"]) == cli.FAILED
    bad, clean = json.loads(capsys.readouterr().out)
    assert bad == {"name": "bad", "error": "checksum mismatch"}
    assert clean["sha256"] == "abc"
    assert vm.calls == ["bad", "clean"]


def test_verify_all_with_no_snapshots(vm, monkeypatch, capsys):
    monkeypatch.setattr(Client, "snapshots", lambda self: {})
    assert cli.main(["--json", "snap", "verify", "--all"]) == 0
    assert json.loads(capsys.readouterr().out) == []


@pytest.mark.parametrize("names", [[], ["--all", "clean"], ["clean", "--all"]])
def test_verify_needs_one_name_or_all(vm, names):
    with pytest.raises(SystemExit) as error:
        cli.main(["snap", "verify", *names])
    assert error.value.code == 2
    assert not vm.calls


def test_an_eeprom_file_must_be_whole(vm, tmp_path, monkeypatch):
    monkeypatch.setattr(Client, "eeprom_write", lambda self, address, data: vm.calls.append((address, len(data))))
    chip = tmp_path / "chip.bin"
    chip.write_bytes(bytes(8191))
    assert cli.main(["eeprom", "load", str(chip)]) == cli.FAILED
    chip.write_bytes(bytes(8192))
    assert cli.main(["eeprom", "load", str(chip)]) == 0
    assert vm.calls == [(0, 8192)]


@pytest.mark.parametrize("line", ["sleep inf", "sleep nan", "sleep -1", "expect a.png --tolerance 256",
                                  "expect a.png -t nan", "expect a.png -t inf", "expect a.png -t -1"])
def test_play_refuses_impossible_values(line, tmp_path, capsys):
    script = tmp_path / "script"
    script.write_text(line)
    assert cli.main(["play", str(script)]) == cli.FAILED


def test_a_recording_that_cannot_start_leaves_the_files_alone(tmp_path, monkeypatch):
    video, trip = tmp_path / "video.h264", tmp_path / "trip.log"
    video.write_bytes(b"before")
    no_picture = Mock()
    no_picture.video.return_value = failing(ApiError(503, {"error": "no picture"}))
    with pytest.raises(ApiError):
        cli.video(no_picture, SimpleNamespace(file=str(video), timeout=1, json=False))
    assert video.read_bytes() == b"before"
    no_picture.video.return_value = iter(())
    with pytest.raises(ValueError, match="first picture"):
        cli.video(no_picture, SimpleNamespace(file=str(video), timeout=1, json=False))
    assert video.read_bytes() == b"before"
    monkeypatch.setattr(cli, "listen", lambda host, port: failing(ConnectionRefusedError()))
    with pytest.raises(ConnectionRefusedError):
        cli.record(None, SimpleNamespace(file=str(trip), host="h", port=1, all=True))
    assert not trip.exists()


def failing(error):
    raise error
    yield
