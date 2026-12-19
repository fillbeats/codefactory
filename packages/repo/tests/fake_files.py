"""A SandboxFiles that works in a local temporary directory: brief §6 test 5's fake.

Only used with repositories the tests create themselves.
"""

from __future__ import annotations

import asyncio
import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class Outcome:
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool = False


class LocalFiles:
    def __init__(self, workdir: Path) -> None:
        self._workdir = workdir
        self.uploads: list[str] = []
        self.commands: list[str] = []
        self.downloads: list[str] = []

    @property
    def workdir(self) -> str:
        return str(self._workdir)

    async def upload(self, source: Path | bytes, destination: str) -> None:
        self.uploads.append(destination)

        def write() -> None:
            data = source if isinstance(source, bytes) else source.read_bytes()
            target = Path(destination)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)

        await asyncio.to_thread(write)

    async def download(self, path: str) -> bytes:
        self.downloads.append(path)
        return await asyncio.to_thread(Path(path).read_bytes)

    async def execute(self, command: str, *, cwd: str | None = None, timeout_s: float = 600) -> Outcome:
        self.commands.append(command)

        def run() -> Outcome:
            done = subprocess.run(  # noqa: S603
                ["bash", "-c", command],  # noqa: S607
                cwd=cwd or self._workdir,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
            return Outcome(done.returncode, done.stdout, done.stderr)

        return await asyncio.to_thread(run)
