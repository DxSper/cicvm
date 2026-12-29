"""What a VM changed in its flash, disk and EEPROM."""

import re
from itertools import zip_longest

# A USB stick is mounted there too, and is not part of the CIC.
LIST = ('(bad=0; for d in /mnt/*; do case "$d" in /mnt/umass*) ;; *) ls -laR "$d" || bad=1;; esac; done; '
        'exit $bad)')
EEPROM_SIZE = 0x2000
ENTRY = re.compile(r"([-a-z])(\S+)\s+\d+\s+\S+\s+\S+\s+(\d+) (\w{3} +\d+\s+\S+) (.+)")
NEAR = 16       # bytes: closer EEPROM changes make one range


def parse(listing: str) -> dict[str, str]:
    """Path -> what identifies its state, from `ls -laR`."""
    files, folder = {}, ""
    for line in listing.split("\n"):
        line = line.removesuffix("\r")
        if line.startswith("/") and line.endswith(":"):
            folder = line[:-1]
        elif entry := ENTRY.fullmatch(line):
            kind, mode, size, date, name = entry.groups()
            if name in (".", ".."):
                continue
            if kind == "d":
                files[f"{folder}/{name}/"] = mode
            else:
                files[f"{folder}/{name}"] = f"{kind}{mode} {size} {date}"
    return files


def ranges(before: bytes, after: bytes) -> list[tuple[int, int]]:
    """First and last address of each changed part."""
    found: list[tuple[int, int]] = []
    for i, (a, b) in enumerate(zip_longest(before, after)):
        if a != b:
            if found and i - found[-1][1] <= NEAR:
                found[-1] = found[-1][0], i
            else:
                found.append((i, i))
    return found


def compare(before: dict[str, str], after: dict[str, str]) -> dict[str, list[str]]:
    return {"added": sorted(after.keys() - before.keys()),
            "changed": sorted(p for p in after.keys() & before.keys() if after[p] != before[p]),
            "removed": sorted(before.keys() - after.keys())}
