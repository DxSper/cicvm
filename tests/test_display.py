import io
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
from PIL import Image

from cicvm.display import HEADER, MAGIC, Display


def frame(seq, pixel):
    return HEADER.pack(MAGIC, seq, 8, 6) + bytes(pixel) * 48


def test_formats_share_one_frame_and_are_encoded_once_across_clients(tmp_path):
    path = tmp_path / "frame.rgb"
    screen = Display(path)
    screen._encode = Mock(wraps=screen._encode)
    assert screen.png() is None
    assert screen.next_jpeg(-1) == (-1, None)
    path.write_bytes(frame(1, (100, 50, 20)))
    with ThreadPoolExecutor(4) as readers:
        results = list(readers.map(lambda i: screen.png() if i % 2 else screen.next_jpeg(-1), range(32)))
    (seq, jpeg), png = results[:2]
    assert seq == 1
    assert Image.open(io.BytesIO(jpeg)).format == "JPEG"
    assert Image.open(io.BytesIO(png)).getpixel((0, 0)) == (100, 50, 20)
    assert results == [(1, jpeg), png] * 16
    assert screen.next_jpeg(1) == (1, None)
    assert screen._encode.call_count == 2
    path.write_bytes(frame(2, (0, 0, 0)))
    assert screen.next_jpeg(1)[1] != jpeg
    assert Image.open(io.BytesIO(screen.png())).getpixel((0, 0)) == (0, 0, 0)
    assert screen._encode.call_count == 4


@pytest.mark.parametrize("data", [
    b"IDF", HEADER.pack(b"WAIT", 2, 1, 1) + b"abc", HEADER.pack(MAGIC, 2, 0, 6),
    HEADER.pack(MAGIC, 2, 0xFFFFFFFF, 0xFFFFFFFF), frame(2, (5, 6, 7))[:-1],
])
def test_bad_header_or_short_frame_retains_previous_picture_and_recovers(tmp_path, data):
    path = tmp_path / "frame.rgb"
    screen = Display(path)
    path.write_bytes(frame(1, (1, 2, 3)))
    original = screen.png()
    path.write_bytes(data)
    assert screen.png() == original
    assert screen.next_jpeg(1) == (1, None)
    path.write_bytes(frame(2, (5, 6, 7)))
    assert screen.png() != original
    assert screen.sequence == 2
