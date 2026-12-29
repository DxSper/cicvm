from http.client import IncompleteRead
from io import BytesIO
from unittest.mock import Mock

from PIL import Image

from cicvm.acceptance import Acceptance, is_blank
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


def test_cleanup_failure_still_stops_the_vm_and_fails_the_trial():
    report = Mock()
    trial = Acceptance(Client(), report)
    trial.vm = Mock()
    trial.vm.delete_snapshot.side_effect = IncompleteRead(b"")
    for step in ("boot", "save", "usb", "copies", "changes", "network", "controls", "reboot", "restore"):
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
