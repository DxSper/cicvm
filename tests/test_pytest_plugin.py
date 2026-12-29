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
