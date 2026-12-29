"""For pytest: `def test_x(cicvm)` gets a VM of its own, restored from a snapshot."""

from __future__ import annotations

import secrets

import pytest

from .client import ApiError, Client

_CAPTURE = pytest.StashKey[tuple[Client, str]]()


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("cicvm")
    group.addoption("--cicvm-snapshot", default="", metavar="NAME", help="restore this snapshot for every CIC test")
    group.addoption("--cicvm-artifacts", default="", metavar="DIR",
                    help="save a failed CIC test's screen, log tail and status here")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item):
    outcome = yield
    report = outcome.get_result()
    if report.failed and report.when in ("setup", "call") and _CAPTURE in item.stash:
        vm, directory = item.stash[_CAPTURE]
        try:
            path = vm.capture(directory, item.nodeid)
            message = f"Failure files in {path}"
        except Exception as e:  # keep the original failure
            message = f"Could not save failure files: {e}"
        report.sections.append(("cicvm", message))


@pytest.fixture
def cicvm(request: pytest.FixtureRequest) -> Client:
    vm = Client(f"test-{secrets.token_hex(4)}", agent="pytest")
    vm.ensure_service()

    def stop():
        try:
            vm.stop()
        except ApiError as e:
            if e.status != 404:  # already gone
                raise

    # Register cleanup early. Even a failed start has a report before teardown.
    request.addfinalizer(stop)
    if directory := request.config.getoption("--cicvm-artifacts"):
        request.node.stash[_CAPTURE] = (vm, directory)
    if snapshot := request.config.getoption("--cicvm-snapshot"):
        vm.start(snapshot=snapshot)
    else:
        vm.start()
    return vm
