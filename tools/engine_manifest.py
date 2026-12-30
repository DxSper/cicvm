"""Record the exact files in a tested Windows engine ZIP for offline upgrades."""

import argparse
import hashlib
import json
import re
import zipfile
from pathlib import Path

MANIFEST = Path(__file__).resolve().parents[1] / "cicvm" / "engine_files.json"


def manifest(archive: Path) -> str:
    files = {}
    seen = set()
    with zipfile.ZipFile(archive) as bundle:
        for entry in bundle.infolist():
            name = entry.filename
            if (not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", name) or not entry.file_size
                    or name.lower() in seen or name.lower() == "version"):
                raise ValueError(f"unexpected engine file {name!r}")
            seen.add(name.lower())
            with bundle.open(entry) as data:
                files[name] = {"size": entry.file_size, "sha256": hashlib.file_digest(data, "sha256").hexdigest()}
    if "qemu-system-sh4.exe" not in files:
        raise ValueError("the archive is missing the Windows engine")
    return json.dumps(files, indent=2, sort_keys=True) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--check", action="store_true", help="compare with the packaged manifest without changing it")
    args = parser.parse_args()
    data = manifest(args.archive)
    if args.check:
        if MANIFEST.read_text(encoding="utf-8") != data:
            parser.error("the packaged manifest does not match the engine archive")
    else:
        MANIFEST.write_text(data, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
