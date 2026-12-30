"""A file is written whole, or an error says that it is not."""

import errno
import os
from pathlib import Path

import pytest

from codefactory.core import write_all


def test_what_the_system_takes_in_parts_is_written_whole(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write = os.write
    monkeypatch.setattr(os, "write", lambda fd, data: write(fd, bytes(data)[:3]))  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    with (tmp_path / "x").open("wb") as f:
        write_all(f.fileno(), b"0123456789")
        write_all(f.fileno(), b"")
    assert (tmp_path / "x").read_bytes() == b"0123456789"


def test_a_disk_that_gets_full_in_the_middle_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """The first part was taken, and the upload counted as complete."""
    room = [5, 2]

    def write(_fd: int, _data: bytes) -> int:
        if not room:
            raise OSError(errno.ENOSPC, "No space left on device")
        return room.pop()

    monkeypatch.setattr(os, "write", write)
    with pytest.raises(OSError, match="No space"):
        write_all(1, b"0123456789")
