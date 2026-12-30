"""Small helpers for files that are opened by their number, for the sake of their mode and flags."""

from __future__ import annotations

import os


def write_all(fd: int, data: bytes) -> None:
    """All of it. ``os.write`` may take a part and say so (a disk that is nearly full, a signal), and the end was
    missing without an error; what does not fit raises here, when the rest is tried."""
    rest = memoryview(data)
    while rest:
        rest = rest[os.write(fd, rest) :]


__all__ = ["write_all"]
