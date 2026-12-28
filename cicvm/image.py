"""The start image. IDEmu builds it for a board without MOST: its CIC skips the start of the network."""

from __future__ import annotations

from pathlib import Path

NAME = "ifs.bin"
# CMOSTStateFSM::fullyOperable(): from Unloaded to FullyOperable at once, or to WaitStarter as in the car.
SKIPS_MOST = bytes.fromhex("63d183640b4102e502e19ea01e18")
STARTS_MOST = bytes.fromhex("63d183640b4107e507e19ea01e18")


def prepare(source: Path, rundir: Path) -> Path:
    """The image to start in this directory, with the MOST network."""
    target = rundir / NAME
    target.write_bytes(source.read_bytes().replace(SKIPS_MOST, STARTS_MOST))
    return target
