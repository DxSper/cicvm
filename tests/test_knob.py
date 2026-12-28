import socket

import pytest

from cicvm.knob import MAX_DATA, Knob


@pytest.fixture
def cic():
    knob = Knob()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", knob.in_port))
        s.settimeout(5)
        yield knob, lambda: s.recv(4096).decode()
    knob.close()


def test_the_hmi_and_channel_4_get_the_same_key(cic):
    knob, received = cic
    knob.key("push", True)
    telegram, message = received(), received()
    assert telegram == "t 001302000102e5010c200c01" + "011d0101001e01"
    assert message == "c 4 " + "0001" + "120000e5010c200c000700ff" + "011d0101001e01" + "fade"


def test_messages_are_numbered_and_carry_their_length(cic):
    knob, received = cic
    knob._sent = 0xFF
    knob.message(0x15, 0x0C, 0xC04, b"\x01")
    knob.message(0x05, 0x00, 0x221, b"")
    assert received() == "c 4 ff010c0000150c0c040c000100ff01fade"
    assert received() == "c 4 00010b0000050002210c000000fffade"


def test_a_message_too_long_is_refused(cic):
    with pytest.raises(ValueError):
        cic[0].message(1, 1, 1, bytes(MAX_DATA + 1))
