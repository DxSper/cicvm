import struct
import zlib

from cicvm.acceptance import Acceptance, is_blank
from cicvm.client import ApiError, Client


def png(pixels: bytes) -> bytes:
    data = zlib.compress(pixels)
    return b"\x89PNG\r\n\x1a\n" + b"".join(
        struct.pack(">I", len(body)) + kind + body + bytes(4) for kind, body in ((b"IDAT", data), (b"IEND", b"")))


def test_blank_display():
    assert is_blank(png(bytes(1000)))
    assert is_blank(b"not a picture")
    assert not is_blank(png(bytes(range(256))))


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
