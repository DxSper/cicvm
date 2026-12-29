"""Input limits shared by the CLI and the local service. Keep offline checks lightweight."""

import re

MAX_AGENT = 40
MAX_WAIT = 900
MAX_HOLD = 10
MAX_TURN = 200
MAX_VOLUME = 64
TRIP_LIMITS = {"speed": 400, "range": 4000, "consumption": 99, "average_speed": 400}

READY_SNAPSHOT = "ready"
SNAPSHOT_NAME = re.compile(r"\w[\w.-]{0,63}")
RESERVED = re.compile(r"(?:con|prn|aux|nul|(?:com|lpt)[1-9])(?:\..*)?", re.I)  # Windows devices
FAULT_BYTES = 511  # e2p_mem_ctl in cic_pci.c, excluding its final NUL
_FAULT = r"(?:pass|fail|fail_next|nak|drop|trunc N|pause N|fail_addr N N)".replace("N", r"(?:0x[\da-fA-F]+|\d+)")
FAULTS = re.compile(rf"\s*(?:{_FAULT}(?:\s*(?:;|=>)\s*{_FAULT})*)?\s*")


def valid_snapshot(name: str) -> bool:
    return bool(SNAPSHOT_NAME.fullmatch(name) and not RESERVED.fullmatch(name))
