"""A task that writes without end, on a computer with a small disk (D-65).

Everything is real but the model: a disk of 6 GB of its own (macOS: ``hdiutil`` needs no root), a gateway, and
`codefactory up --mode host`, where no container sets a limit.
"""

from __future__ import annotations

import asyncio
import contextlib
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import AsyncGenerator, Awaitable, Callable
from pathlib import Path

from local_apps import check, command

from codefactory.contracts import ErrorInfo
from codefactory.core.machine_keys import MachineKey
from codefactory.machine.config import MachineConfig
from codefactory.machine.room import GB


def steps(calm: Path) -> list[str]:
    """What the scripted model runs: it writes for ever, until ``calm`` is there."""
    return [f"test -e {calm} && echo done > DONE.txt || cat /dev/zero > big", "true"]


@contextlib.asynccontextmanager
async def small_disk() -> AsyncGenerator[Path | None]:
    """A disk of 6 GB; None where only root could make one."""
    if sys.platform != "darwin":
        yield None
        return

    def run(*args: str) -> None:
        subprocess.run(["/usr/bin/hdiutil", *args], check=True, capture_output=True, timeout=60)  # noqa: S603

    with tempfile.TemporaryDirectory(prefix="cf-eval-disk-") as folder:
        disk, mount = Path(folder) / "small", Path(folder) / "mount"
        mount.mkdir()
        await asyncio.to_thread(
            run, "create", "-size", "6g", "-type", "SPARSE", "-fs", "APFS", "-volname", "cf-eval-small", str(disk)
        )
        await asyncio.to_thread(
            run, "attach", "-nobrowse", "-owners", "on", "-mountpoint", str(mount), f"{disk}.sparseimage"
        )
        try:
            yield mount
        finally:
            await asyncio.to_thread(run, "detach", "-force", str(mount))


async def a_task_never_fills_the_disk(
    *,
    disk: Path,
    config: MachineConfig,
    key: MachineKey,
    gateway_url: str,
    new_task: Callable[[], Awaitable[str]],
    ended: Callable[[str], Awaitable[tuple[str, ErrorInfo | None]]],
) -> str:
    """``ended``: waits for the task's end."""
    least = shutil.disk_usage(disk).free

    async def look() -> None:
        nonlocal least
        while True:
            least = min(least, shutil.disk_usage(disk).free)
            await asyncio.sleep(0.05)

    async with command(config, key, gateway_url, on=disk) as up:
        looking = asyncio.create_task(look())
        try:
            up.mode = ["--mode", "host", "--yes"]
            up.start()
            await up.says("Connected to Code Factory")
            status, error = await ended(await new_task())
            check(status == "failed" and error is not None, f"a task that filled the disk {status}")
            check(error is not None and error.code == "computer_disk_full", f"it ended for another reason: {error}")
            check(least > 0, "the disk was full for a moment")
            check(shutil.disk_usage(disk).free > 5 * GB, "what the task wrote is still there")
            check(up.said().count("Connected to Code Factory") == 1, "the command lost its connection over it")

            other_files = disk / "photos"  # the user's own: now there is no room for a task
            with other_files.open("wb") as out:
                for _ in range(25):
                    await asyncio.to_thread(out.write, b"x" * (100 * 1024 * 1024))
            (disk / "calm").touch()
            waiting = await new_task()
            await up.says("Trying again in")
            check("disk has only" in up.said(), "nobody was told why no task starts")
            other_files.unlink()
            status, error = await ended(waiting)
            check(status == "succeeded", f"the task that waited for room {status}: {error}")
            check(await up.end(signal.SIGINT) == 0, "Ctrl-C did not end the command cleanly")
        finally:
            looking.cancel()
    return f"stopped with {least / GB:.1f} GB left; the next task waited until there was room, and ran"
