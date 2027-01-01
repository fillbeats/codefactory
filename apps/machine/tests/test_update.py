"""``codefactory update`` and the notice that there is one (D-103)."""

from __future__ import annotations

import zipfile
from pathlib import Path

import httpx
import pytest

from codefactory.core import ConfigError
from codefactory.machine import build, update

GATEWAY = "https://cf.example"
MACHINE, CORE = "codefactory-machine", "codefactory-core"


def server(files: dict[str, bytes]) -> httpx.MockTransport:
    def answer(request: httpx.Request) -> httpx.Response:
        body = files.get(request.url.path)
        return httpx.Response(404) if body is None else httpx.Response(200, content=body)

    return httpx.MockTransport(answer)


def test_wheels_are_told_apart_by_their_code_only(tmp_path: Path) -> None:
    def wheel(folder: str, code: str, note: str) -> dict[str, str]:
        (tmp_path / folder).mkdir()
        with zipfile.ZipFile(tmp_path / folder / "codefactory_core-0.1.0-py3-none-any.whl", "w") as archive:
            archive.writestr("codefactory/core/a.py", code)
            archive.writestr("codefactory_core-0.1.0.dist-info/RECORD", note)
        return build.of_wheels(tmp_path / folder)

    first = wheel("a", "x = 1\n", "one")
    assert list(first) == [CORE]
    assert wheel("b", "x = 1\n", "two") == first
    assert wheel("c", "x = 2\n", "one") != first
    assert build.parse(build.lines(first)) == first


def test_only_what_is_installed_here_counts() -> None:
    mine = {MACHINE: "a" * 64}
    assert not build.differs(mine, {MACHINE: "a" * 64, CORE: "b" * 64})
    assert build.differs(mine, {MACHINE: "c" * 64})
    assert not build.differs(mine, {})
    assert build.parse("<html>nope</html>\nrm -rf /\n") == {}


@pytest.mark.parametrize(
    ("served", "outdated"),
    [(f"{MACHINE} {'a' * 64}\n", False), (f"{MACHINE} {'b' * 64}\n", True), (None, False)],
)
async def test_the_notice(monkeypatch: pytest.MonkeyPatch, served: str | None, outdated: bool) -> None:
    def installed() -> dict[str, str]:
        return {MACHINE: "a" * 64}

    monkeypatch.setattr(update, "of_installed", installed)
    files = {} if served is None else {"/dist/build.txt": served.encode()}
    assert (await update.newer_build(GATEWAY, transport=server(files)) is not None) is outdated


async def test_update_runs_the_servers_install_script(tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    script = f"#!/bin/sh\ntouch '{marker}'\n".encode()
    assert await update.install(GATEWAY, transport=server({"/install.sh": script})) == 0
    assert marker.exists()


@pytest.mark.parametrize("files", [{}, {"/install.sh": b"<html>sign in</html>"}])
async def test_anything_else_is_not_run(files: dict[str, bytes]) -> None:
    with pytest.raises(ConfigError) as refused:
        await update.install(GATEWAY, transport=server(files))
    assert refused.value.code == "update_unavailable"
