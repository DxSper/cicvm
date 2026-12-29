from unittest.mock import Mock

import pytest

from cicvm import client


def test_stalled_service_does_not_trigger_a_second_launch(monkeypatch):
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
    monkeypatch.setattr(client.Client, "_request", Mock(side_effect=ConnectionRefusedError))
    assert not client.Client().running()
