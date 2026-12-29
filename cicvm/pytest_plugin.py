"""For pytest: `def test_x(cicvm)` gets a VM of its own, restored from a snapshot."""

from __future__ import annotations

import contextlib
import secrets
from collections.abc import Iterator

import pytest

from .client import ApiError, Client


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.getgroup("cicvm").addoption(
        "--cicvm-snapshot", default="", metavar="NAME", help="snapshot that each test with a CIC starts from")


@pytest.fixture
def cicvm(pytestconfig: pytest.Config) -> Iterator[Client]:
    vm = Client(f"test-{secrets.token_hex(4)}", agent="pytest")
    vm.ensure_service()
    try:
        vm.start()
        if snapshot := pytestconfig.getoption("--cicvm-snapshot"):
            vm.restore(snapshot)
        yield vm
    finally:
        with contextlib.suppress(ApiError):
            vm.stop()
