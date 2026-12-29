from http.client import IncompleteRead
from io import BytesIO
from unittest.mock import Mock

import pytest
from PIL import Image

from cicvm.acceptance import Acceptance, Failed, is_blank
from cicvm.client import ApiError, Client


def png(pixels: bytes) -> bytes:
    out = BytesIO()
    Image.frombytes("L", (len(pixels), 1), pixels).save(out, "PNG")
    return out.getvalue()


def test_blank_display():
    assert is_blank(png(bytes(1000)))
    assert is_blank(b"not a picture")
    assert not is_blank(png(bytes(range(256))))
    assert not is_blank(png(b"\0\xff"))


@pytest.mark.parametrize("result", [{"sha256": None, "backup": False}, {"sha256": "abc", "backup": True}])
def test_acceptance_rejects_an_unverified_or_incomplete_new_snapshot(result):
    trial = Acceptance(Client(), Mock())
    trial.no_files = Mock()
    trial.sh = Mock()
    trial.vm = Mock()
    trial.vm.verify_snapshot.return_value = result
    with pytest.raises(Failed):
        trial.save()
    trial.vm.save.assert_called_once_with(trial.snapshot)
    trial.vm.verify_snapshot.assert_called_once_with(trial.snapshot)


def test_direct_start_checks_the_snapshot_contents_too():
    trial = Acceptance(Client(), Mock())
    trial.vm = Mock()
    trial.vm.start.return_value = {"snapshot": trial.snapshot}
    trial.vm.run.return_value = ("other state", 0)
    with pytest.raises(Failed, match="file in guest memory"):
        trial.direct()
    trial.vm.stop.assert_called_once_with()
    trial.vm.start.assert_called_once_with(snapshot=trial.snapshot)
    trial.vm.run.assert_called_once_with(f"cat {trial.marker}")


def test_cleanup_failure_still_stops_the_vm_and_fails_the_trial():
    report = Mock()
    trial = Acceptance(Client(), report)
    trial.vm = Mock()
    trial.vm.delete_snapshot.side_effect = IncompleteRead(b"")
    for step in ("boot", "save", "usb", "copies", "changes", "network", "controls", "reboot", "restore", "direct"):
        setattr(trial, step, lambda: None)
    assert not trial.run()
    trial.vm.stop.assert_called_once()
    assert report.call_args.args[:2] == ("cleanup", False)


def test_a_failed_step_ends_the_trial_and_cleans_up():
    calls, steps = [], []

    class Broken:
        def __getattr__(self, name):
            def call(*args, **kwargs):
                calls.append(name)
                if name == "start":
                    raise ApiError(500, {"error": "no firmware"})
            return call

    trial = Acceptance(Client("x", port=1), lambda *step: steps.append(step))
    trial.vm = Broken()
    assert not trial.run()
    assert [(step[0], step[1], step[3]) for step in steps] == [("boot", False, "no firmware")]
    assert calls == ["start", "delete_snapshot", "stop"]
