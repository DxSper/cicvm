import gzip
import os
import re
import shlex
import tarfile
from pathlib import PurePosixPath
from unittest.mock import Mock

import pytest

from cicvm import transfer
from cicvm.guest import ShellError


@pytest.fixture
def archive(tmp_path):
    source = tmp_path / "short file"
    source.write_bytes(bytes(range(256)) + b"\x00\n\r\n\r")
    file = tmp_path / "file.tar"
    with tarfile.open(file, "w", format=tarfile.GNU_FORMAT) as tar:
        tar.add(source, arcname=source.name)
    return file


def test_staged_copy_is_exact_and_each_command_fits_the_terminal(archive):
    sent = bytearray()
    shell = Mock()

    def run(command):
        assert len(command.encode().replace(b"'", b"'\\''")) + 100 < 1024
        if command.startswith("print "):
            operation, flag, data, redirect, target = shlex.split(command)
            assert operation == "print" and flag == "-n"
            assert redirect == (">>" if sent else ">")
            assert target.endswith(".gz")
            assert re.fullmatch(r"(?:\\0[0-7]{3})+", data)
            sent.extend(int(digits, 8) for digits in re.findall(r"\\0([0-7]{3})", data))
        return "", 0

    shell.run.side_effect = run
    with transfer.stage(shell, archive) as staged:
        assert staged.startswith("/dev/shmem/cicvm-")
        assert gzip.decompress(sent) == archive.read_bytes()
        assert shell.run.call_args.args[0] == f"gzip -dc < {staged}.gz > {staged}"
    shell.run.assert_called_with(f"rm -f {staged} {staged}.gz")


@pytest.mark.parametrize("fail", ["print", "gzip"])
def test_failed_staging_is_removed_before_falling_back(archive, fail):
    shell = Mock()
    shell.run.side_effect = lambda command: ("", int(command.startswith(fail)))
    with transfer.stage(shell, archive) as staged:
        assert staged is None
        assert shell.run.call_args.args[0].startswith("rm -f ")


def test_destination_errors_never_retry_over_usb(archive):
    shell = Mock()
    shell.run.return_value = "", 0
    with pytest.raises(ShellError, match="cannot write"), transfer.stage(shell, archive) as staged:
        assert staged
        raise ShellError("cannot write")
    shell.run.assert_called_with(f"rm -f {staged} {staged}.gz")


@pytest.mark.parametrize("data", [os.urandom(2048), bytes(transfer.SEND_ARCHIVE + 1)])
def test_large_or_incompressible_upload_does_not_use_the_terminal(archive, data):
    archive.write_bytes(data)
    shell = Mock()
    with transfer.stage(shell, archive) as staged:
        assert staged is None
    shell.run.assert_not_called()


def test_receive_preserves_tar_metadata_and_quotes_guest_file_names(archive, tmp_path):
    shell = Mock()
    shell.run_bytes.return_value = gzip.compress(archive.read_bytes()), 0
    target = tmp_path / "copy.tar"
    assert transfer.receive(shell, target, PurePosixPath("/test folder/-a's"))
    assert target.read_bytes() == archive.read_bytes()
    sent = shlex.split(shell.run_bytes.call_args.args[0])
    assert sent[sent.index("-C") + 1:sent.index("&&")] == ["/test folder", "--", "-a's"]
    assert shell.run.call_args.args[0].startswith("rm -f ")


@pytest.mark.parametrize("mode", ["missing", "no data", "cut short", "noise", "damaged"])
def test_unreadable_serial_copy_never_leaves_a_partial_archive(archive, tmp_path, mode):
    content = gzip.compress(archive.read_bytes())
    reply = {"missing": (b"no gzip", 127), "no data": (b"", 0), "cut short": (content[:-4], 0),
             "noise": (content + b"unexpected", 0), "damaged": (content[:-8] + bytes(8), 0)}
    shell = Mock()
    shell.run_bytes.return_value = reply[mode]
    target = tmp_path / "copy.tar"
    assert not transfer.receive(shell, target, PurePosixPath("/source"))
    assert not target.exists()
    assert shell.run.call_args.args[0].startswith("rm -f ")
