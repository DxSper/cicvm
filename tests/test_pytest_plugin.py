from unittest.mock import Mock, call

import pytest

from cicvm import pytest_plugin
from cicvm.client import ApiError, Client

pytest_plugins = ["pytester"]


@pytest.fixture
def vms(monkeypatch):
    made = []

    def make(name, agent):
        made.append(Mock(spec=Client, vm=name))
        return made[-1]

    monkeypatch.setattr(pytest_plugin, "Client", make)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    return made


def run(pytester, *options):
    pytester.makepyfile("def test_one(cicvm): cicvm.press('menu')\ndef test_two(cicvm): assert False")
    return pytester.runpytest_inprocess("-p", "cicvm.pytest_plugin", *options)


def test_each_test_has_a_vm_of_its_own(pytester, vms):
    run(pytester, "--cicvm-snapshot", "clean").assert_outcomes(passed=1, failed=1)
    first, second = vms
    assert first.vm != second.vm
    start = [call.ensure_service(), call.start(), call.restore("clean")]
    assert first.method_calls == [*start, call.press("menu"), call.stop()]
    assert second.method_calls == [*start, call.stop()]


def test_a_vm_that_does_not_start_is_stopped(pytester, vms, monkeypatch):
    make = pytest_plugin.Client

    def broken(name, agent):
        vm = make(name, agent)
        vm.start = Mock(side_effect=ApiError(503, {"error": "no engine"}))
        return vm

    monkeypatch.setattr(pytest_plugin, "Client", broken)
    run(pytester).assert_outcomes(errors=2)
    assert all(vm.stop.called for vm in vms)


def test_artifacts_are_taken_after_failure_and_before_teardown(pytester, vms):
    result = run(pytester, "--cicvm-artifacts", "out")
    result.assert_outcomes(passed=1, failed=1)
    first, second = vms
    first.capture.assert_not_called()
    assert second.capture.call_args.args[0] == "out"
    assert second.capture.call_args.args[1].endswith("::test_two")
    assert [c[0] for c in second.method_calls][-2:] == ["capture", "stop"]
    assert "Failure files in" in result.stdout.str()


def test_failure_during_restore_can_be_inspected_even_when_capture_also_fails(pytester, vms, monkeypatch):
    make = pytest_plugin.Client

    def broken(name, agent):
        vm = make(name, agent)
        vm.restore.side_effect = ApiError(409, {"error": "no snapshot"})
        vm.capture.side_effect = OSError("files unavailable")
        return vm

    monkeypatch.setattr(pytest_plugin, "Client", broken)
    result = run(pytester, "--cicvm-snapshot", "missing", "--cicvm-artifacts", "out")
    result.assert_outcomes(errors=2)
    assert all(vm.capture.called and vm.stop.called for vm in vms)
    assert "no snapshot" in result.stdout.str() and "files unavailable" in result.stdout.str()


@pytest.mark.parametrize("code", [404, 409])
def test_only_a_missing_vm_is_ignored_at_teardown(pytester, vms, monkeypatch, code):
    make = pytest_plugin.Client

    def missing(name, agent):
        vm = make(name, agent)
        vm.stop.side_effect = ApiError(code, {"error": "stop failed"})
        return vm

    monkeypatch.setattr(pytest_plugin, "Client", missing)
    run(pytester).assert_outcomes(passed=1, failed=1, errors=0 if code == 404 else 2)
