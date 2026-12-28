import socket
import struct
import time

import pytest

from cicvm.video import FIRST, LAST, START_CODE, Video

SPS, PPS, KEY, PICTURE = b"\x67\x42\xc0\x1e", b"\x68\xce", b"\x65\x88key", b"\x41\x9apicture"


def packet(unit, place=FIRST | LAST):
    return struct.pack(">I", len(unit) | place) + unit


@pytest.fixture
def played():
    """A Video, and the engine's end of its connection."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        video = Video(server.getsockname()[1])
        engine = server.accept()[0]
        yield video, engine
        video.close()
        engine.close()
        video.join(5)


def pictures(video, count):
    deadline = time.monotonic() + 5
    while (video.status() or {}).get("pictures", 0) != count:
        assert time.monotonic() < deadline
        time.sleep(0.01)


def read(viewer):
    units = []
    while unit := viewer.next(0.3):
        units.append(unit.removeprefix(START_CODE))
    return units


def test_a_viewer_who_comes_late_starts_at_the_last_key_picture(played):
    video, engine = played
    engine.sendall(b"".join(map(packet, (SPS, PPS, KEY, PICTURE, KEY + b"2", PICTURE))))
    pictures(video, 4)
    viewer = video.watch()
    assert read(viewer) == [SPS, PPS, KEY + b"2", PICTURE]
    engine.sendall(packet(PICTURE + b"2"))
    assert read(viewer) == [PICTURE + b"2"]


def test_a_unit_sent_in_pieces(played):
    video, engine = played
    engine.sendall(packet(SPS) + packet(PPS) + packet(KEY[:3], FIRST) + packet(b"middle", 0) + packet(KEY[3:], LAST))
    pictures(video, 1)
    assert read(video.watch()) == [SPS, PPS, KEY[:3] + b"middle" + KEY[3:]]


def test_the_end_of_the_playback_closes_the_viewers(played):
    video, engine = played
    viewer = video.watch()
    engine.sendall(packet(SPS) + packet(PPS) + packet(KEY) + packet(b"", 0))
    assert read(viewer) == [SPS, PPS, KEY]
    assert viewer.closed
    assert video.status() is None
    assert read(video.watch()) == []


def test_after_a_snapshot_pictures_wait_for_a_key_picture(played):
    video, engine = played
    engine.sendall(packet(SPS) + packet(PPS) + packet(KEY) + packet(PICTURE, FIRST))
    pictures(video, 1)
    video.cut()
    viewer = video.watch()
    engine.sendall(packet(b"rest", LAST) + packet(PICTURE) + packet(KEY + b"2") + packet(PICTURE))
    assert read(viewer) == [SPS, PPS, KEY + b"2", PICTURE]


def test_an_engine_that_dies_does_not_leave_the_thread_running(played):
    video, engine = played
    engine.close()
    video.join(5)
    assert not video.is_alive()


def test_the_end_of_the_engine_closes_the_viewers(played):
    video, engine = played
    engine.sendall(packet(SPS) + packet(PPS) + packet(KEY))
    pictures(video, 1)
    viewer = video.watch()
    engine.close()
    assert read(viewer) == [SPS, PPS, KEY]
    assert viewer.closed and video.status() is None
