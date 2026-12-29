import json
import socket
from datetime import datetime

import pytest

from cicvm import image
from cicvm.car import (
    BUTTON,
    CLOCK,
    CLUSTER,
    CONFIGURATION,
    IGNITION,
    IGNITION_ON,
    JOIN,
    KEYS,
    KNOB,
    MAX_DATA,
    PANEL,
    POWER,
    RANGE,
    SPEED,
    VEHICLE,
    VOLUME,
    WHEEL,
    Car,
    clock,
    clock_time,
    messages,
)


@pytest.fixture
def cic():
    """The car, what the CIC receives from it, and what the CIC sends to it."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        car = Car()
        car.in_port = s.getsockname()[1]
        s.settimeout(5)

        def received() -> tuple[int, bytes]:
            line = s.recv(4096).decode()
            return int(line[2]), bytes.fromhex(line[4:])

        def send(channel: int, frame: str) -> None:
            s.sendto(f"c {channel} {frame}".encode(), ("127.0.0.1", car.out_port))

        yield car, received, send
    car.close()


def message(received):
    channel, frame = received()
    assert channel == 4
    (block, function, operation, data), = messages(frame)
    assert operation == 0x0C
    return block, function, data


def test_messages_are_numbered_and_carry_their_length(cic):
    car, received, _ = cic
    position, count, _, *rest = car.state
    car.state = [position, count, 0xFF, *rest]
    car.message(*PANEL, POWER, b"\x01")
    car.message(*VEHICLE, 0x221, b"")
    assert received() == (4, bytes.fromhex("ff010c0101150c0c040c000100ff01fade"))
    assert received() == (4, bytes.fromhex("00010b0101050002210c000000fffade"))
    with pytest.raises(ValueError):
        car.message(1, 1, 1, bytes(MAX_DATA + 1))


def test_a_frame_holds_several_messages():
    frame = bytes.fromhex("0202" "1001011502000100000500ff0101000401fade"
                          "140101150c000100000900ff0101000c010c050c04fade")
    assert list(messages(frame)) == [(WHEEL, 1, 0, bytes.fromhex("0101000401")),
                                     (PANEL, 1, 0, bytes.fromhex("0101000c010c050c04"))]


def test_the_cic_joins_the_network_and_finds_the_car(cic):
    car, received, send = cic
    send(3, "03006a931efd010300")
    assert [received() for _ in JOIN] == [(3, bytes.fromhex(event)) for event in JOIN]
    assert message(received) == (VEHICLE, IGNITION, IGNITION_ON)
    assert message(received)[:2] == (CLUSTER, CLOCK)
    send(4, "00010b04010101000001000000fffade")
    assert message(received) == ((1, 1), 0, bytes(VEHICLE + PANEL + WHEEL + KNOB + CLUSTER))


def test_a_subscriber_gets_the_present_state(cic):
    _, received, send = cic
    send(4, "0201140101150c000100000900ff0101000c010c050c04fade")
    assert message(received) == (PANEL, VOLUME, bytes(2))
    assert message(received) == (PANEL, POWER, bytes(1))


def test_the_clock_has_the_layout_of_the_cluster():
    assert clock(datetime(2026, 12, 28, 22, 33, 16)) == bytes.fromhex("0000 05 162110 1c0f0c 07ea")


@pytest.mark.parametrize(("index", "bad"), [(0, 65536), (1, -1), (2, 256), (3, 1), (4, [1]),
                                            (5, float("nan")), (6, [[5, 0, 544, "not hex"]])])
def test_damaged_snapshot_never_half_updates_the_car(cic, index, bad):
    car, _, _ = cic
    before = car.state
    state = car.state
    state[0] += 1
    state[index] = bad
    with pytest.raises(ValueError):
        car.state = state
    assert car.state == before


def test_drive_sends_what_changed_and_keeps_it(cic):
    car, received, send = cic
    assert car.drive(speed=50.5).speed == 50.5
    assert message(received) == (VEHICLE, SPEED, (505).to_bytes(2, "big"))
    car.drive(range=432)
    assert message(received) == (CLUSTER, RANGE, bytes.fromhex("000001b0000001"))
    car.message(*VEHICLE, SPEED, b"\x04\xb0")
    message(received)
    assert car.drive().speed == 50.5            # asking sends nothing
    car.drive(range=433)
    assert message(received)[1] == RANGE
    car.drive(speed=50.5, range=432)
    message(received), message(received)
    saved = json.loads(json.dumps(car.state))
    car.drive(speed=0)
    message(received)
    car.state = saved
    assert car.drive() == (50.5, 432, 7.5, 50)
    send(4, "02010d01010500022101000200ff0000fade")
    assert message(received) == (VEHICLE, SPEED, (505).to_bytes(2, "big"))


def test_the_clock_goes_on_from_the_time_it_is_told(cic):
    car, received, send = cic
    car.message(*CLUSTER, CLOCK, clock(datetime(2020, 1, 2, 3, 4, 5)))
    car.message(*CLUSTER, CLOCK, b"\xff")
    message(received), message(received)
    car.state = json.loads(json.dumps(car.state))
    send(4, "02010e0101e000051501000200ff0000fade")
    block, function, data = message(received)
    assert (block, function) == (CLUSTER, CLOCK)
    assert 0 <= (clock_time(data) - datetime(2020, 1, 2, 3, 4, 4)).total_seconds() < 10


def test_only_the_state_of_the_car_lasts(cic):
    car, received, send = cic
    car.message(*VEHICLE, 0x228, b"\x05")
    car.message(*PANEL, VOLUME, b"\x02\x01")
    message(received), message(received)
    send(4, "02011201010500000100000700ff01010002280221fade")
    assert message(received) == (VEHICLE, 0x228, b"\x05")
    message(received)
    send(4, "0201140101150c000100000900ff0101000c010c050c04fade")
    assert message(received) == (PANEL, VOLUME, bytes(2))


def test_the_hmi_configures_the_knob(cic):
    car, received, send = cic
    assert not car.wait_for_hmi(0)
    send(4, "4001140101e5010c3000000900ff1d01030000007fff1efade")
    assert message(received) == (KNOB, CONFIGURATION, bytes([1, 0x1D, 3, 0]))
    assert message(received)[1] == 0xC10
    assert car.wait_for_hmi(5)


def test_press_is_down_then_up(cic):
    car, received, _ = cic
    for name in KEYS.keys() - {"power"}:
        field, direction, bits = KEYS[name]
        car.press(name, 0)
        down, up = message(received), message(received)
        assert down[:2] == up[:2] == (KNOB, BUTTON)
        assert down[2][3:] == bytes([1, direction, field, bits])
        assert up[2][3:] == bytes([0, 0, field, bits])
        assert up[2][2] != down[2][2]
    car.press("power", 0)
    assert [message(received) for _ in range(2)] == [(PANEL, POWER, b"\x01"), (PANEL, POWER, b"\x00")]


def test_turn_moves_one_step_at_a_time(cic):
    car, received, _ = cic
    start = car.state[0]
    car.turn(-3)
    positions = [int.from_bytes(message(received)[2][3:5], "big") for _ in range(3)]
    assert positions == [start - 1, start - 2, start - 3]


def test_volume_goes_by_small_groups_of_steps(cic):
    car, received, _ = cic
    car.volume(6)
    car.volume(-1)
    turns = [message(received)[2] for _ in range(6)]
    assert turns == [b"\x02\x04", bytes(2), b"\x02\x02", bytes(2), b"\x01\x01", bytes(2)]


def test_the_start_of_the_network_is_restored(tmp_path):
    source, rundir = tmp_path / "source.bin", tmp_path / "run"
    rundir.mkdir()
    for before, after in ((image.SKIPS_MOST, image.STARTS_MOST), (b"other", b"other")):
        source.write_bytes(b"\x00" + before + b"\x01")
        assert image.prepare(source, rundir).read_bytes() == b"\x00" + after + b"\x01"


def test_a_cut_frame_is_ignored(cic):
    car, received, send = cic
    configure = "02010f01e501c30000000900ff01"
    assert list(messages(bytes.fromhex(configure))) == []
    send(4, "")
    car.message(*VEHICLE, SPEED, b"")
    assert message(received) == (VEHICLE, SPEED, b"")


def test_the_knob_counts_as_in_the_car():
    knob = object.__new__(Car)
    knob._count = 0
    counts = [knob._next() for _ in range(300)]
    assert counts[:254] == list(range(1, 0xFF)) and counts[254:256] == [1, 2]
