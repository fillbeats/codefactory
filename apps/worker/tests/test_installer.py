"""``curl … | sh``: the script as a shell runs it, with stand-ins for ``curl`` and ``uv`` (D-44, D-61)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from codefactory.core import Settings
from codefactory.worker.machines.composition import unpublished_image
from codefactory.worker.machines.installer import install_script

GATEWAY = "https://machines.example.com"
TOOLS = ("sh", "cat", "chmod", "mkdir", "dirname")


@pytest.fixture
def computer(tmp_path: Path) -> Path:
    """A home, and a PATH with only what every computer has."""
    (tmp_path / "bin").mkdir()
    for tool in TOOLS:
        found = shutil.which(tool)
        assert found
        (tmp_path / "bin" / tool).symlink_to(found)
    (tmp_path / "home").mkdir()
    return tmp_path


def program(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{text}\n")
    path.chmod(0o755)


def uv(computer: Path, path: Path) -> None:
    folder = computer / "home" / ".local" / "bin"
    program(path, f'if [ "$2" = dir ]; then echo {folder}; else echo "$@" > {computer}/uv.args; fi')


def install(computer: Path, script: str | None = None, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - the script under test, with a PATH of its own
        [str(computer / "bin" / "sh")],
        input=install_script(GATEWAY) if script is None else script,
        env={"PATH": str(computer / "bin"), "HOME": str(computer / "home")} | env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_our_packages_come_only_from_our_index_whatever_the_user_set(computer: Path) -> None:
    """With ``index-strategy = "unsafe-best-match"`` in the user's own uv settings, a look-alike of our package on PyPI
    with a higher version was installed instead of ours."""
    program(computer / "bin" / "curl", "exit 1")
    uv(computer, computer / "bin" / "uv")
    done = install(computer)
    assert done.returncode == 0, done.stderr
    asked = (computer / "uv.args").read_text()
    assert f"--index codefactory={GATEWAY}/dist/simple/ --index-strategy first-index" in asked
    assert f"--constraints {GATEWAY}/dist/constraints.txt" in asked
    assert "codefactory login" in done.stdout and "Add it to your PATH" in done.stdout


@pytest.mark.parametrize("folder", [".local/bin", ".cargo/bin", "my bin"])
def test_uv_is_installed_when_it_is_missing(computer: Path, folder: str) -> None:
    place = computer / "home" / folder
    uv(computer, computer / "uv")
    program(
        computer / "bin" / "curl",
        f'echo \'mkdir -p "{place}"; cat {computer}/uv > "{place}/uv"; chmod 755 "{place}/uv"\'',
    )
    env = {"XDG_BIN_HOME": str(place)} if folder == "my bin" else {}
    done = install(computer, **env)
    assert done.returncode == 0, done.stderr
    assert (computer / "uv.args").exists()


@pytest.mark.parametrize("curl", ["exit 6", "echo 'exit 1'", "echo 'true'"])
def test_without_uv_it_says_what_to_do(computer: Path, curl: str) -> None:
    program(computer / "bin" / "curl", curl)
    done = install(computer)
    assert done.returncode == 1 and "uv could not be installed" in done.stderr and "docs.astral.sh" in done.stderr
    assert "Installed:" not in done.stdout


def test_a_download_that_breaks_off_runs_nothing(computer: Path) -> None:
    for name in ("curl", "uv"):
        program(computer / "bin" / name, f"echo {name} >> {computer}/ran")
    script = install_script(GATEWAY)
    end = script.rindex("main")
    for length in range(0, end, 7):
        install(computer, script[:length])
    assert not (computer / "ran").exists()
    install(computer)
    assert (computer / "ran").exists()


def test_the_gateways_address_cannot_become_a_command(computer: Path) -> None:
    for name in ("curl", "uv"):
        program(computer / "bin" / name, "true")
    bad = f"https://x.example/$(touch {computer}/ran)'; touch {computer}/ran; '"
    install(computer, install_script(bad))
    assert not (computer / "ran").exists()


@pytest.mark.parametrize(
    ("url", "image", "own", "warned"),
    [
        (GATEWAY, "codefactory-sandbox:local", None, "codefactory-sandbox:local"),
        (GATEWAY, "codefactory-sandbox:local", "registry.example.com/sandbox:1", None),
        (GATEWAY, "registry.example.com/sandbox:1", None, None),
        ("http://127.0.0.1:8782", "codefactory-sandbox:local", None, None),
    ],
)
def test_an_image_nobody_can_download_is_said_at_the_start(
    url: str, image: str, own: str | None, warned: str | None
) -> None:
    settings = Settings(_env_file=None, machine_public_url=url, sandbox_image=image, machine_sandbox_image=own)  # pyright: ignore[reportCallIssue]
    assert unpublished_image(settings) == warned
