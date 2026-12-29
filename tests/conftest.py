import pytest
from fastapi.testclient import TestClient

from cicvm.paths import Paths
from cicvm.server import create_app

LOCAL = "http://127.0.0.1:7785"


@pytest.fixture
def app(tmp_path):
    """The service, without engine nor firmware."""
    return create_app(Paths(tmp_path, tmp_path / "engine.exe", tmp_path / "firmware"))


@pytest.fixture
def http(app):
    with TestClient(app, base_url=LOCAL) as client:
        yield client
