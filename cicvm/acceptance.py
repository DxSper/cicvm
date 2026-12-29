"""`cicvm test`: does what an installer needs, on a VM of its own, and checks every result."""

from __future__ import annotations

import secrets
import socket
import struct
import tempfile
import time
from http.client import HTTPException
from io import BytesIO
from pathlib import Path

from PIL import Image

from .client import ApiError, Client

FLASH, DISK = "/mnt/HBpersistence", "/mnt/hbuser"
EEPROM_BYTE = 0x1FFF
FTP = 21
NOBODY = 0x7F, 0x01, 0x7FF      # a function of the car that no program of the CIC knows
MESSAGES = 60                   # more than the CIC's driver keeps for a slow reader
SCRIPT = """\
#!/bin/ksh
cp "$1/token.txt" {flash} || exit 1
cp "$1/token.txt" {disk} || exit 1
cp "$1/token.txt" "$1/result.txt" || exit 1
echo installed
"""


class Failed(RuntimeError):
    pass


def expect(what: str, found, wanted) -> None:
    if found != wanted:
        raise Failed(f"{what}: {found!r} instead of {wanted!r}")


def is_blank(png: bytes) -> bool:
    """Whether every pixel is the same, or the file is not a PNG."""
    try:
        with Image.open(BytesIO(png), formats=["PNG"]) as image:
            return all(low == high for low, high in image.convert("RGB").getextrema())
    except OSError:
        return True


class Acceptance:
    def __init__(self, vm: Client, report):
        self.token = secrets.token_hex(4)
        self.vm = Client(f"test-{self.token}", vm.agent, vm.port)
        self.snapshot = f"test-{self.token}"
        self.marker = f"/dev/shmem/cicvm-{self.token}"
        self.files = [f"{folder}/cicvm-{self.token}" for folder in (FLASH, DISK)]
        self.report = report
        self.eeprom = b""

    def run(self, reboot: bool = True) -> bool:
        steps = [self.boot, self.save, self.usb, self.copies, self.changes, self.network, self.controls,
                 self.reboot, self.restore, self.direct]
        if not reboot:
            steps.remove(self.reboot)
        passed = False
        try:
            for step in steps:
                start = time.monotonic()
                try:
                    step()
                except (ApiError, Failed, OSError, HTTPException) as e:
                    self.report(step.__name__, False, time.monotonic() - start, str(e))
                    return False
                self.report(step.__name__, True, time.monotonic() - start, step.__doc__)
            passed = True
        finally:
            errors = []
            for clean in (lambda: self.vm.delete_snapshot(self.snapshot), self.vm.stop):
                try:
                    clean()
                except (ApiError, OSError, HTTPException) as e:
                    errors.append(str(e))
            if passed and errors:
                self.report("cleanup", False, 0, "; ".join(errors))
        return not errors

    def sh(self, command: str, status: int = 0) -> str:
        output, found = self.vm.run(command)
        expect(f"exit status of '{command}'", found, status)
        return output.strip()

    def boot(self) -> None:
        """the shell answers and the display shows a picture"""
        self.vm.start()
        expect("uname -s", self.sh("uname -s"), "QNX")
        self.sh("exit 7", 7)
        expect("blank display", is_blank(self.vm.screenshot()), False)

    def no_files(self) -> None:
        for file in self.files:
            self.sh(f"test ! -e {file}")

    def save(self) -> None:
        """a snapshot is saved and its checksum verified"""
        self.no_files()
        self.sh(f"echo {self.token} > {self.marker}")
        self.eeprom = self.vm.eeprom_read(EEPROM_BYTE, 1)
        self.vm.save(self.snapshot)
        check = self.vm.verify_snapshot(self.snapshot)
        expect("snapshot checksum", bool(check.get("sha256")), True)
        expect("using backup metadata", check.get("backup"), False)

    def usb(self) -> None:
        """a script on a USB stick writes to the flash, the disk and the stick"""
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "token.txt").write_text(self.token, newline="\n")
            Path(folder, "install.sh").write_text(SCRIPT.format(flash=self.files[0], disk=self.files[1]), newline="\n")
            mount = self.vm.plug(folder, usb0=True)["mount"]
        expect("script output", self.sh(f"ksh {mount}/install.sh /fs/usb0"), "installed")
        self.vm.unplug()
        expect("file on the stick", self.vm.stick_file("result.txt"), self.token.encode())

    def copies(self) -> None:
        """a folder goes to the CIC and comes back the same"""
        copy = f"{DISK}/copy-{self.token}"
        contents = {"Mixed Case.txt": self.token.encode(), "big": secrets.token_bytes(200_000)}
        with tempfile.TemporaryDirectory() as folder:
            source, back = Path(folder, "source"), Path(folder, "back")
            source.mkdir()
            for name, data in contents.items():
                Path(source, name).write_bytes(data)
            self.vm.push(source, copy)
            self.vm.pull(copy, back)
            expect("files copied back", {file.name: file.read_bytes() for file in back.iterdir()} == contents, True)
            sample = source / "-all bytes.bin"
            sample.write_bytes(bytes(range(256)) + b"\r\n\x00\r")
            self.vm.push(sample, copy)
            received = self.vm.pull(f"{copy}/{sample.name}", back)
            expect("binary file copied back", received.read_bytes() == sample.read_bytes(), True)

    def changes(self) -> None:
        """the new files and the EEPROM byte are listed"""
        self.vm.eeprom_write(EEPROM_BYTE, bytes([self.eeprom[0] ^ 0xFF]))
        found = self.vm.changes()
        expect("new files listed", [file for file in self.files if file in found["added"]], self.files)
        expect("EEPROM byte listed", any(a <= EEPROM_BYTE <= b for a, b in found["eeprom"]), True)

    def network(self) -> None:
        """an open port of the CIC answers"""
        port = self.vm.connect([(0, FTP)])["ports"][str(FTP)]
        with socket.create_connection(("127.0.0.1", port), 10) as connection:
            connection.settimeout(20)
            with connection.makefile("rb") as stream:
                expect("FTP greeting", stream.read(4), b"220 ")
        self.vm.disconnect()

    def controls(self) -> None:
        """a program reads every MOST message, in order"""
        received = f"/dev/shmem/most-{self.token}"
        reader = self.sh(f"cat /dev/ipc/ioc/ch4 > {received} 2>/dev/null & sleep 1; echo $!").splitlines()[-1]
        for i in range(MESSAGES):
            self.vm.most(*NOBODY, bytes([i]))
        time.sleep(1)
        self.sh(f"kill {reader}")
        with tempfile.TemporaryDirectory() as folder:
            self.vm.pull(received, Path(folder, "most"))
            data = Path(folder, "most").read_bytes()
        sent = struct.pack(">BBH", *NOBODY)
        expect("messages", [m[-1] for m in data.split(b"\xfa\xde") if sent in m], list(range(MESSAGES)))

    def reboot(self) -> None:
        """the flash, the disk and the EEPROM keep their contents"""
        self.vm.reboot()
        for file in self.files:
            expect(file, self.sh(f"cat {file}"), self.token)
        expect("EEPROM byte", self.vm.eeprom_read(EEPROM_BYTE, 1)[0], self.eeprom[0] ^ 0xFF)

    def restore(self) -> None:
        """the snapshot undoes everything"""
        self.vm.restore(self.snapshot)
        self.no_files()
        expect("EEPROM byte", self.vm.eeprom_read(EEPROM_BYTE, 1), self.eeprom)

    def direct(self) -> None:
        """a new VM starts directly from the saved state"""
        self.vm.stop()
        status = self.vm.start(snapshot=self.snapshot)
        expect("selected snapshot", status.get("snapshot"), self.snapshot)
        expect("file in guest memory", self.sh(f"cat {self.marker}"), self.token)
        expect("blank display", is_blank(self.vm.screenshot()), False)
