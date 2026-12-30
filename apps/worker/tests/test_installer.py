"""``curl … | sh``: the script as a shell runs it, with stand-ins for ``curl`` and ``uv`` (D-44, D-61)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from codefactory.core import Settings
from codefactory.worker.machines.composition import unpublished_image
from codefactory.worker.machines.installer import PackageIndex, install_script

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
    text = f"""
case "$2 $3" in
  "dir --bin") echo {folder} ;;
  "install --help") echo "  -c, --constraints <CONSTRAINTS>" ;;
  "list ") cat {computer}/installed 2>/dev/null ;;
  *) echo "$@" > {computer}/uv.args; exit ${{UV_EXIT:-0}} ;;
esac"""
    program(path, text)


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
    assert "tool install --force" in asked
    assert "codefactory login" in done.stdout and "Add it to your PATH" in done.stdout


@pytest.mark.parametrize("others", ["", "black v25.1.0\n- black\n"])
def test_an_update_keeps_the_old_command_until_the_new_one_is_there(computer: Path, others: str) -> None:
    """With ``--force`` uv removed the old one first: a connection that broke then left no command at all. Our packages
    have the same version number in every release, so they are named to be installed again."""
    program(computer / "bin" / "curl", "exit 1")
    uv(computer, computer / "bin" / "uv")
    (computer / "installed").write_text(f"{others}codefactory-machine v0.2.0\n- codefactory\n")
    script = install_script(GATEWAY, ["codefactory-core", "codefactory-machine", "$(touch x)"])
    done = install(computer, script)
    assert done.returncode == 0, done.stderr
    asked = (computer / "uv.args").read_text()
    again = "--reinstall-package codefactory-core --reinstall-package codefactory-machine --python"
    assert f"tool install --upgrade {again}" in asked and "--force" not in asked
    failed = install(computer, script, UV_EXIT="2")
    assert failed.returncode == 1 and "The version you had is still there" in failed.stderr
    assert "Installed:" not in failed.stdout


def test_a_failed_first_installation_says_so(computer: Path) -> None:
    program(computer / "bin" / "curl", "exit 1")
    uv(computer, computer / "bin" / "uv")
    (computer / "installed").write_text("codefactory-machine-tools v1\n")
    done = install(computer, UV_EXIT="2")
    assert done.returncode == 1 and "could not be installed" in done.stderr and "Installed:" not in done.stdout


def test_an_old_uv_is_named_as_the_reason(computer: Path) -> None:
    program(computer / "bin" / "curl", "exit 1")
    program(computer / "bin" / "uv", 'case "$1" in --version) echo "uv 0.4.30" ;; *) echo "unexpected"; exit 2 ;; esac')
    done = install(computer)
    assert done.returncode == 1 and "uv 0.4.30 is too old" in done.stderr and "uv self update" in done.stderr


def test_a_package_of_ours_that_is_missing_is_not_looked_for_elsewhere(tmp_path: Path) -> None:
    """Answered with "not found", uv went on to PyPI, where anyone can have a package of that name."""
    (tmp_path / "codefactory_machine-0.2.0-py3-none-any.whl").write_bytes(b"x")
    index = PackageIndex(tmp_path)
    assert index.projects() == ["codefactory-machine"]
    for name in ("codefactory-core", "openhands-sdk"):
        page = index.project_page(name)
        assert page is not None and "<a " not in page
    assert index.project_page("requests") is None and index.project_page("../x") is None


PLACES = {
    ".local/bin": {},
    ".cargo/bin": {},
    "my bin": {"XDG_BIN_HOME": "{home}/my bin"},
    "data/bin": {"XDG_DATA_HOME": "{home}/data/share"},
    "tools": {"UV_INSTALL_DIR": "{home}/tools"},
}


@pytest.mark.parametrize("folder", PLACES)
def test_uv_is_installed_when_it_is_missing(computer: Path, folder: str) -> None:
    place = computer / "home" / folder
    uv(computer, computer / "uv")
    program(
        computer / "bin" / "curl",
        f'echo \'mkdir -p "{place}"; cat {computer}/uv > "{place}/uv"; chmod 755 "{place}/uv"\'',
    )
    (computer / "home" / "data" / "share").mkdir(parents=True)
    env = {name: value.format(home=computer / "home") for name, value in PLACES[folder].items()}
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
