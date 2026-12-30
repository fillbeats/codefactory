"""Room on this computer's disk (D-65). It is the user's own, with their other work on it: a task starts only while
there is some, and is stopped before the disk is full, whoever fills it."""

from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from codefactory.contracts import ErrorInfo
from codefactory.contracts.machines import MachineMode
from codefactory.core import ConfigError
from codefactory.sandbox.connection import connect

GB = 1024**3
TO_START = 4 * GB
TO_GO_ON = 2 * GB
"""A fast disk takes more than 2 GB in a second. It is looked at four times in one, and what writes is ended at once."""


@dataclass(frozen=True, slots=True)
class Room:
    """The disks that tasks write to: each by a folder on it."""

    folders: tuple[Path, ...]
    to_start: int = TO_START
    to_go_on: int = TO_GO_ON

    def free(self) -> int | None:
        """On the fullest of them; None when it cannot be told (then it is no reason to stop anything)."""
        known = [free for folder in self.folders if (free := _free(folder)) is not None]
        return min(known, default=None)

    def check(self) -> None:
        """Raises a ``ConfigError`` when no task should start now."""
        free = self.free()
        if free is not None and free < self.to_start:
            raise ConfigError(
                "computer_disk_full",
                f"This computer's disk has only {_gb(free)} GB left. A task starts when there are {_gb(self.to_start)} "
                "GB: make some room first.",
            )

    def runs_out(self) -> ErrorInfo | None:
        """Why a running task must stop; None while there is room."""
        free = self.free()
        if free is None or free >= self.to_go_on:
            return None
        return ErrorInfo(
            code="computer_disk_full",
            message=f"The disk of the computer this ran on has only {_gb(free)} GB left, so the task was stopped "
            "before the disk was full. Make some room there and start the task again.",
        )


def room_for(mode: MachineMode, folders: Iterable[Path]) -> Room:
    """``folders``: this command's own. In Docker mode the sandboxes are where Docker keeps them: on Linux perhaps
    another disk, on a Mac or with Docker Desktop a file on this one."""
    docker = _docker_folder() if mode == "docker" else None
    return Room((*folders, docker) if docker is not None else tuple(folders))


def _docker_folder() -> Path | None:
    try:
        client = connect()
        try:
            info = cast(dict[str, object], client.info())  # pyright: ignore[reportUnknownMemberType] - docker has no types
            root = str(info.get("DockerRootDir") or "")
        finally:
            client.close()
    except Exception:  # not there now: whoever needs it says so
        return None
    return Path(root) if root.startswith("/") and os.path.exists(root) else None


def _free(folder: Path) -> int | None:
    """Of the disk this folder is on, or will be on when it is made."""
    for path in (folder, *folder.parents):
        try:
            disk = os.statvfs(path)
        except FileNotFoundError:
            continue
        except OSError:
            return None
        return disk.f_bavail * disk.f_frsize
    return None


def _gb(size: int) -> str:
    return f"{size / GB:.1f}".removesuffix(".0")
