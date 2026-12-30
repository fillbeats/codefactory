"""Where a run's artifacts go (brief §4.6). Local directory now; S3-compatible later behind the same protocol."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path
from typing import Any, Protocol

from codefactory.core import redact_record, redact_text


class ArtifactStore(Protocol):
    def location(self, task_id: str) -> str:
        """Where this task's artifacts live, for ``RunResult.artifacts_path``."""
        ...

    async def write_text(self, task_id: str, name: str, text: str) -> None: ...

    async def write_json(self, task_id: str, name: str, value: dict[str, Any]) -> None: ...

    async def append_jsonl(self, task_id: str, name: str, record: dict[str, Any]) -> None: ...

    async def write_bytes(self, task_id: str, name: str, data: bytes) -> None:
        """Binary artifacts (the delivery bundle), stored as they are: not redacted, which would corrupt them."""
        ...

    async def read_bytes(self, task_id: str, name: str) -> bytes: ...

    async def delete(self, task_id: str, name: str) -> None:
        """Remove one artifact; a missing one is not an error."""
        ...


class LocalArtifactStore:
    """``<root>/<task-id>/<name>``. Every text and record is redacted before it is written."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def location(self, task_id: str) -> str:
        return str(self._dir(task_id))

    def _dir(self, task_id: str) -> Path:
        if not task_id or "/" in task_id or "\\" in task_id or task_id in (".", ".."):
            raise ValueError("invalid task id for an artifact path")
        return self.root / task_id

    def _path(self, task_id: str, name: str) -> Path:
        path = (self._dir(task_id) / name).resolve()
        if not path.is_relative_to(self._dir(task_id).resolve()):
            raise ValueError("artifact name escapes the task directory")
        return path

    async def write_text(self, task_id: str, name: str, text: str) -> None:
        await asyncio.to_thread(self._write, self._path(task_id, name), redact_text(text), "w")

    async def write_json(self, task_id: str, name: str, value: dict[str, Any]) -> None:
        text = json.dumps(redact_record(value), indent=2, sort_keys=True, default=str) + "\n"
        await asyncio.to_thread(self._write, self._path(task_id, name), text, "w")

    async def append_jsonl(self, task_id: str, name: str, record: dict[str, Any]) -> None:
        line = json.dumps(redact_record(record), sort_keys=True, default=str) + "\n"
        await asyncio.to_thread(self._write, self._path(task_id, name), line, "a")

    async def write_bytes(self, task_id: str, name: str, data: bytes) -> None:
        await asyncio.to_thread(self._write_bytes, self._path(task_id, name), data)

    async def read_bytes(self, task_id: str, name: str) -> bytes:
        return await asyncio.to_thread(self._path(task_id, name).read_bytes)

    async def read_part(self, task_id: str, name: str, *, offset: int, size: int) -> tuple[bytes, int]:
        """``size`` bytes from ``offset`` on, and how large the whole is. Only that part is read."""
        path = self._path(task_id, name)

        def read() -> tuple[bytes, int]:
            with path.open("rb") as f:
                f.seek(offset)
                return f.read(size), os.fstat(f.fileno()).st_size

        return await asyncio.to_thread(read)

    async def exists(self, task_id: str, name: str) -> bool:
        """Whether there is such an artifact. A name that is none is not there."""
        try:
            return await asyncio.to_thread(self._path(task_id, name).is_file)
        except (OSError, ValueError):
            return False

    async def delete(self, task_id: str, name: str) -> None:
        await asyncio.to_thread(self._path(task_id, name).unlink, missing_ok=True)

    async def move_in(self, task_id: str, name: str, source: Path) -> None:
        """Make ``source`` (a finished file on the same volume) the artifact, by rename: nothing read into memory."""
        target = self._path(task_id, name)

        def move() -> None:
            target.parent.mkdir(parents=True, exist_ok=True)
            os.chmod(source, 0o600)
            os.replace(source, target)

        await asyncio.to_thread(move)

    async def clear(self, task_id: str, folder: str) -> None:
        """Remove one sub-folder of the task's artifacts (``previews``, ``checks``), if there is one."""
        path = self._path(task_id, folder)
        if path == self._dir(task_id).resolve() or path.is_symlink():
            raise ValueError("not a sub-folder of the task's artifacts")
        await asyncio.to_thread(shutil.rmtree, path, True)

    @staticmethod
    def _write_bytes(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)

    @staticmethod
    def _write(path: Path, text: str, mode: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open(mode, encoding="utf-8") as f:
            f.write(text)
