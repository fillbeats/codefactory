"""Room on the user's disk (D-65)."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from codefactory.core import ConfigError
from codefactory.machine import room as room_module
from codefactory.machine.room import GB, Room, room_for


def disks(monkeypatch: pytest.MonkeyPatch, free: dict[str, float]) -> None:
    def statvfs(path: str | os.PathLike[str]) -> object:
        name = str(path)
        if name not in free:
            raise FileNotFoundError(name)
        if free[name] < 0:
            raise PermissionError(name)
        return SimpleNamespace(f_bavail=int(free[name] * GB / 4096), f_frsize=4096)

    monkeypatch.setattr(os, "statvfs", statvfs)


def test_a_task_starts_only_where_there_is_room(monkeypatch: pytest.MonkeyPatch) -> None:
    room = Room((Path("/home/me/.codefactory/runs"), Path("/var/lib/docker")))
    disks(monkeypatch, {"/": 50, "/var/lib/docker": 4.5})
    room.check()
    assert room.runs_out() is None

    disks(monkeypatch, {"/": 50, "/var/lib/docker": 2.5})
    with pytest.raises(ConfigError, match=r"only 2\.5 GB left.*4 GB"):
        room.check()
    assert room.runs_out() is None, "one that runs may use what is left, but for the last of it"

    disks(monkeypatch, {"/": 1.94, "/var/lib/docker": 40})
    full = room.runs_out()
    assert full is not None and full.code == "computer_disk_full" and "1.9 GB" in full.message


def test_a_disk_that_cannot_be_asked_stops_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    disks(monkeypatch, {"/": -1})
    room = Room((Path("/home/me"),))
    room.check()
    assert room.free() is None and room.runs_out() is None


def test_docker_keeps_its_sandboxes_where_it_says(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    said: dict[str, object] = {"DockerRootDir": str(tmp_path)}
    monkeypatch.setattr(room_module, "connect", lambda: SimpleNamespace(info=lambda: said, close=lambda: None))
    mine = Path("/home/me/.codefactory")
    assert room_for("docker", [mine]).folders == (mine, tmp_path)
    assert room_for("host", [mine]).folders == (mine,)
    said["DockerRootDir"] = "/var/lib/docker-in-the-vm-of-docker-desktop"
    assert room_for("docker", [mine]).folders == (mine,)

    def away() -> object:
        raise RuntimeError("Docker is not running")

    monkeypatch.setattr(room_module, "connect", away)
    assert room_for("docker", [mine]).folders == (mine,)
