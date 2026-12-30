"""``curl … | sh``: the script as a shell runs it, with stand-ins for ``curl`` and ``uv`` (D-44, D-61)."""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

from codefactory.core import Settings
from codefactory.worker.machines.composition import unpublished_image
from codefactory.worker.machines.installer import ARCHIVE, PackageIndex, install_script, release_script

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
    # The user's shell does not have the place that this script just found.
    assert "Add it to your PATH" in done.stdout and "tool update-shell" in done.stdout
    (computer / "uv.args").unlink()
    program(computer / "bin" / "curl", "exit 1")  # again, in the same shell: uv is there
    assert install(computer, **env).returncode == 0 and (computer / "uv.args").exists()


@pytest.mark.parametrize("curl", ["exit 6", "echo 'exit 1'", "echo 'true'"])
def test_without_uv_it_says_what_to_do(computer: Path, curl: str) -> None:
    program(computer / "bin" / "curl", curl)
    done = install(computer)
    assert done.returncode == 1 and "uv could not be installed" in done.stderr and "docs.astral.sh" in done.stderr
    assert "Installed:" not in done.stdout


@pytest.mark.parametrize("script", [install_script(GATEWAY), release_script("https://github.com/x/y")])
def test_a_download_that_breaks_off_runs_nothing(computer: Path, script: str) -> None:
    for name in ("curl", "uv"):
        program(computer / "bin" / name, f"echo {name} >> {computer}/ran")
    (computer / "bin" / "sed").symlink_to(shutil.which("sed") or "")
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


# ------------------------------------------------------------------------------------- from a GitHub release (D-84)

ROOT = Path(__file__).resolve().parents[3]
FOR_A_RELEASE = ("curl", "tar", "gzip", "sed", "basename", "rm", "mv", "sha256sum", "shasum", "perl")


@pytest.fixture(scope="module")
def release() -> ModuleType:
    spec = importlib.util.spec_from_file_location("build_release", ROOT / "deploy/build_release.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def wheel(folder: Path, name: str, *needs: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(folder / f"{name}-0.2.0-py3-none-any.whl", "w") as archive:
        lines = [f"Name: {name}", *(f"Requires-Dist: {need}" for need in needs)]
        archive.writestr(f"{name}-0.2.0.dist-info/METADATA", "\n".join(lines) + "\n\nRequires-Dist: openhands-text\n")


@pytest.fixture
def published(computer: Path, release: ModuleType) -> Path:
    """A release as ``deploy/build_release.py`` makes it, on a computer with uv."""
    for tool in FOR_A_RELEASE:
        if found := shutil.which(tool):
            (computer / "bin" / tool).symlink_to(found)
    uv(computer, computer / "bin" / "uv")
    wheel(computer / "wheels", "codefactory_machine", "codefactory-core>=0.1", "httpx>=0.28")
    wheel(computer / "wheels", "codefactory_core")
    (computer / "wheels/constraints.txt").write_text("httpx==0.28.1\n")
    release.build(computer / "wheels", computer / "release")
    return computer / "release"


def test_the_script_in_the_repository_is_the_one_we_test(release: ModuleType) -> None:
    """After a change of installer.py: ``uv run python deploy/build_release.py --script-only``."""
    assert (ROOT / "install.sh").read_text() == release_script(release.REPOSITORY)


@pytest.mark.parametrize("data", ["", "my data 100%"])
def test_a_release_is_installed_from_a_folder_of_this_computer(computer: Path, published: Path, data: str) -> None:
    """A space in the folder's name ended the index's address: uv then looked for our packages on PyPI."""
    (computer / "installed").write_text("codefactory-machine v0.2.0\n")
    keep = computer / "home" / (data or ".local/share") / "codefactory"
    old = keep / "packages/simple/codefactory-gone"
    old.mkdir(parents=True)
    env = {"CODEFACTORY_RELEASE_URL": published.as_uri()} | ({"XDG_DATA_HOME": str(keep.parent)} if data else {})
    done = install(computer, release_script("https://github.com/x/y"), **env)
    assert done.returncode == 0, done.stderr
    asked = (computer / "uv.args").read_text()
    index = str(keep / "packages/simple").replace("%", "%25").replace(" ", "%20")
    assert f"--index codefactory=file://{index}/ --index-strategy first-index" in asked
    assert f"--constraints {keep}/packages/constraints.txt" in asked
    assert "--upgrade --reinstall-package codefactory-core --reinstall-package codefactory-machine --python" in asked
    assert not old.exists() and not (keep / "new").exists()
    page = (keep / "packages/simple/codefactory-core/index.html").read_text()
    assert "../../files/codefactory_core-0.2.0-py3-none-any.whl#sha256=" in page
    assert (keep / "packages/files/codefactory_core-0.2.0-py3-none-any.whl").is_file()
    assert "MIT License" in (keep / "packages/NOTICE").read_text() and "Noncommercial" in done.stdout


@pytest.mark.parametrize("fault", ["changed", "cut off", "no checksum", "nothing there"])
def test_a_damaged_or_missing_release_changes_nothing(computer: Path, published: Path, fault: str) -> None:
    archive = published / ARCHIVE
    if fault == "changed":
        archive.write_bytes(archive.read_bytes() + b"x")
    elif fault == "cut off":
        archive.write_bytes(archive.read_bytes()[:200])
    elif fault == "no checksum":
        archive.with_name(f"{ARCHIVE}.sha256").unlink()
    else:
        archive.unlink()
    before = computer / "home/.local/share/codefactory/packages/simple"
    before.mkdir(parents=True)
    done = install(computer, release_script("https://github.com/x/y"), CODEFACTORY_RELEASE_URL=published.as_uri())
    assert done.returncode == 1 and "Run this again" in done.stderr
    assert not (computer / "uv.args").exists() and before.is_dir()
    assert not (computer / "home/.local/share/codefactory/new").exists()


@pytest.mark.parametrize(
    ("env", "asked"),
    [({}, "releases/latest/download"), ({"CODEFACTORY_RELEASE": "v0.1.0"}, "releases/download/v0.1.0")],
)
def test_the_latest_release_unless_another_is_named(
    computer: Path, published: Path, env: dict[str, str], asked: str
) -> None:
    (computer / "bin/curl").unlink()
    program(computer / "bin" / "curl", f'echo "$@" >> {computer}/curl.args; exit 22')
    done = install(computer, release_script("https://github.com/x/y"), **env)
    assert done.returncode == 1 and "the download did not work" in done.stderr
    assert f"https://github.com/x/y/{asked}/{ARCHIVE}" in (computer / "curl.args").read_text()


def test_a_release_without_one_of_our_packages_is_not_made(computer: Path, release: ModuleType) -> None:
    """uv would look for it on PyPI, where anyone can have a package of that name."""
    wheel(computer / "wheels", "codefactory_machine", "codefactory-core", "openhands-sdk==1.0", "httpx")
    assert release.missing(computer / "wheels") == ["codefactory-core", "openhands-sdk"]
    with pytest.raises(SystemExit, match="codefactory-core"):
        release.build(computer / "wheels", computer / "release")
    assert not (computer / "release").exists()


def test_windows_is_told_about_wsl(computer: Path) -> None:
    program(computer / "bin" / "uname", "echo MINGW64_NT-10.0")
    done = install(computer)
    assert done.returncode == 1 and "WSL" in done.stderr


def test_alpine_is_refused_before_anything_is_downloaded(computer: Path) -> None:
    """tree-sitter has no build for musl and does not compile there: after minutes, an error nobody can read."""
    for name in ("curl", "uv"):
        program(computer / "bin" / name, f"echo {name} >> {computer}/ran")
    (computer / "etc").mkdir()
    (computer / "etc/alpine-release").write_text("3.22.0\n")
    done = install(computer, CODEFACTORY_ROOT=str(computer))
    assert done.returncode == 1 and "Alpine" in done.stderr and not (computer / "ran").exists()
