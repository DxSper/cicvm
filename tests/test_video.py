import queue
import socket
import struct
import threading
import time
from fractions import Fraction

import av
import pytest
from PIL import Image

from cicvm import video as video_module
from cicvm.video import FIRST, LAST, START_CODE, Decoder, Video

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


def h264(count, size=(64, 48)):
    """The NAL units of a stream made by a real encoder, one per picture."""
    encoder = av.CodecContext.create("libx264", "w")
    encoder.width, encoder.height, encoder.pix_fmt, encoder.time_base = *size, "yuv420p", Fraction(1, 25)
    encoder.options = {"tune": "zerolatency", "x264-params": "slices=1:sliced-threads=0:repeat-headers=1:annexb=1"}
    stream = b""
    for n in range(count):
        frame = av.VideoFrame.from_image(Image.new("RGB", size, (200, 30 + n, 40)))
        frame.pts = n
        stream += b"".join(bytes(packet) for packet in encoder.encode(frame))
    units = stream.replace(START_CODE, START_CODE[1:]).split(START_CODE[1:])[1:]
    return [unit for unit in units if unit[0] & 31 != 6]


def receive(engine, size):
    data = b""
    while len(data) < size:
        data += engine.recv(size - len(data))
    return data


def test_the_engine_gets_the_decoded_pictures(played):
    _, engine = played
    engine.settimeout(5)
    for unit in h264(3):
        engine.sendall(packet(unit))
    width, height = struct.unpack(">II", receive(engine, 8))
    assert (width, height) == (64, 48)
    pixels = receive(engine, width * height * 2)
    blue, luma, red = pixels[0], pixels[1], pixels[2]
    assert red > 180 and blue < 128 and 60 < luma < 120


def test_a_broken_picture_does_not_stop_the_next_ones(played):
    _, engine = played
    engine.settimeout(5)
    units = h264(2)
    for unit in [*units[:2], b"\x65\x88" + b"\xff" * 40, *units]:
        engine.sendall(packet(unit))
    assert struct.unpack(">II", receive(engine, 8)) == (64, 48)


def test_a_decoder_that_is_behind_still_shows_pictures(monkeypatch):
    monkeypatch.setattr(video_module, "LATE_PICTURE", 0)
    shown = queue.Queue()
    decoder = Decoder(shown.put)
    for unit in h264(30):
        decoder.put(START_CODE + unit)
    pictures = [shown.get(timeout=5) for _ in range(30)]
    decoder.close()
    assert all(struct.unpack(">II", picture[:8]) == (64, 48) for picture in pictures)


def test_units_that_are_not_pictures_do_not_stop_the_decoder():
    shown = queue.Queue()
    decoder = Decoder(shown.put)
    filler, message = b"\x0c" + b"\xff" * 40 + b"\x80", b"\x06\x05\x01\x00\x80"
    for unit in h264(3):
        for piece in (message, unit, filler):
            decoder.put(START_CODE + piece)
        if unit[0] & 31 in (1, 5):
            assert struct.unpack(">II", shown.get(timeout=5)[:8]) == (64, 48)
    decoder.close()


def test_closing_a_viewer_wakes_who_waits_for_it(played):
    viewer = played[0].watch()
    waiting = threading.Thread(target=viewer.next)
    waiting.start()
    viewer.close()
    waiting.join(5)
    assert not waiting.is_alive()


def test_a_viewer_who_reads_too_slowly_is_let_go(played, monkeypatch):
    monkeypatch.setattr(video_module, "VIEWER_UNITS", 4)
    video, engine = played
    viewer = video.watch()
    engine.sendall(b"".join(map(packet, (SPS, PPS, KEY, *[PICTURE] * 9))))
    pictures(video, 10)
    assert len(read(viewer)) == 4
    assert viewer.closed and not video._viewers


def test_a_unit_cut_in_the_middle_is_dropped(played):
    video, engine = played
    engine.sendall(packet(SPS) + packet(PPS) + packet(KEY[:3], FIRST) + bytes(4) + packet(KEY[3:], LAST) + packet(KEY))
    pictures(video, 1)
    assert read(video.watch()) == [SPS, PPS, KEY]
