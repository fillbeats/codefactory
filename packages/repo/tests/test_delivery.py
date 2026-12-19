"""Delivery helpers: names, commit_change and bundle_change (LocalFiles), push_bundle into local bare repositories."""

from __future__ import annotations

import base64
import subprocess
import tempfile
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import SecretStr

from codefactory.core import RepoError
from codefactory.repo import (
    AUTHOR_EMAIL,
    AUTHOR_NAME,
    bundle_change,
    commit_change,
    default_branch,
    default_commit_message,
    push_bundle,
)

from .fake_files import LocalFiles

TOKEN = "ghs_pushtokenfortestsonly000000000000"  # noqa: S105 - test value


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],  # noqa: S607
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def matching(directory: Path, pattern: str) -> set[Path]:
    return set(directory.glob(pattern))


@pytest.fixture
def origin(tmp_path: Path) -> tuple[Path, Path, str]:
    """A remote ``<root>/acme/web.git`` and a clone of it in ``work`` with the agent's change staged.

    Returns (git root, work, base sha).
    """
    root = tmp_path / "remote"
    seed = tmp_path / "seed"
    seed.mkdir()
    git(seed, "init", "-q", "-b", "main")
    (seed / "README.md").write_text("# web\n")
    git(seed, "add", "-A")
    git(seed, "commit", "-q", "-m", "first")
    (seed / "app.py").write_text("print(1)\n")
    git(seed, "add", "-A")
    git(seed, "commit", "-q", "-m", "second")
    (root / "acme").mkdir(parents=True)
    git(tmp_path, "clone", "-q", "--bare", str(seed), str(root / "acme" / "web.git"))
    work = tmp_path / "work"
    git(tmp_path, "clone", "-q", "--depth", "1", f"file://{root}/acme/web.git", str(work))
    base = git(work, "rev-parse", "HEAD")
    # A hook that must never run, and repo config that must not change the commit.
    hooks = work / ".git" / "hooks"
    for name in ("pre-commit", "commit-msg", "post-commit", "post-checkout"):
        (hooks / name).write_text(f"#!/bin/sh\ntouch {tmp_path}/hook-ran-{name}\nexit 1\n")
        (hooks / name).chmod(0o755)
    git(work, "config", "commit.gpgsign", "true")
    git(work, "config", "user.name", "Someone Else")
    (work / "HELLO.md").write_text("hello\n")
    (work / "app.py").write_text("print(2)\n")
    (work / ".cf-hidden").mkdir()
    (work / ".cf-hidden" / "test_secret.py").write_text("assert True\n")
    git(work, "add", "-A")
    return root, work, base


def test_default_branch_and_message() -> None:
    assert default_branch("Add dark mode to the settings page, please!", "0190abcd-1234") == (
        "codefactory/add-dark-mode-to-the-settings-0190abcd"
    )
    assert default_branch("¿¿??", "basic") == "codefactory/change-basic"
    msg = default_commit_message("Fix the login bug\n\nIt fails on Safari.", "t-1")
    assert msg.startswith("Fix the login bug\n\nFix the login bug\n\nIt fails on Safari.")
    assert msg.endswith("Code Factory task: t-1\n")
    long = default_commit_message("x" * 200, "t-2").splitlines()[0]
    assert len(long) <= 72


async def test_commit_change_makes_one_clean_commit(origin: tuple[Path, Path, str], tmp_path: Path) -> None:
    _, work, base = origin
    files = LocalFiles(work)
    sha = await commit_change(files, workdir=str(work), branch="codefactory/hello-1", message="Add hello\n")

    assert sha == git(work, "rev-parse", "HEAD")
    assert git(work, "symbolic-ref", "--short", "HEAD") == "codefactory/hello-1"
    assert git(work, "rev-parse", "HEAD~1") == base
    assert git(work, "log", "-1", "--format=%an <%ae>|%cn <%ce>|%s") == (
        f"{AUTHOR_NAME} <{AUTHOR_EMAIL}>|{AUTHOR_NAME} <{AUTHOR_EMAIL}>|Add hello"
    )
    assert set(git(work, "show", "--name-only", "--format=", "HEAD").splitlines()) == {"HELLO.md", "app.py"}
    assert not matching(tmp_path, "hook-ran-*"), "repository hooks must not run"
    assert (work / ".cf-hidden" / "test_secret.py").is_file(), "hidden checks stay in the tree, out of the commit"


async def test_commit_change_rebases_agent_commits_onto_the_base(origin: tuple[Path, Path, str]) -> None:
    _, work, base = origin
    git(work, "-c", "core.hooksPath=/dev/null", "commit", "-q", "--no-gpg-sign", "-m", "agent committed this")
    (work / "MORE.md").write_text("more\n")
    git(work, "add", "-A")
    sha = await commit_change(
        LocalFiles(work), workdir=str(work), branch="codefactory/x-1", message="Change", base_sha=base
    )
    assert git(work, "rev-parse", f"{sha}~1") == base, "exactly one commit on top of the base"
    assert "MORE.md" in git(work, "show", "--name-only", "--format=", sha)


async def test_commit_change_refuses_bad_input(origin: tuple[Path, Path, str]) -> None:
    _, work, _ = origin
    for branch in ("../x", "-x", "a..b", "a/.b", "x.lock", "HEAD", "a b"):
        with pytest.raises(RepoError) as caught:
            await commit_change(LocalFiles(work), workdir=str(work), branch=branch, message="m")
        assert caught.value.code == "bad_branch"
    with pytest.raises(RepoError):
        await commit_change(LocalFiles(work), workdir=str(work), branch="ok", message="  ")


async def test_commit_change_with_nothing_staged_fails(origin: tuple[Path, Path, str]) -> None:
    _, work, _ = origin
    git(work, "reset", "-q", "--hard")
    with pytest.raises(RepoError) as caught:
        await commit_change(LocalFiles(work), workdir=str(work), branch="codefactory/x", message="m")
    assert caught.value.code == "commit_failed"


async def bundle(origin: tuple[Path, Path, str], tmp_path: Path, branch: str = "codefactory/hello-1") -> Path:
    _, work, base = origin
    files = LocalFiles(work)
    await commit_change(files, workdir=str(work), branch=branch, message="Add hello")
    staging = tmp_path / "sbx-tmp"
    staging.mkdir(exist_ok=True)
    data = await bundle_change(files, workdir=str(work), base_sha=base, branch=branch, staging_dir=str(staging))
    assert data.startswith(b"# v")
    assert list(staging.iterdir()) == [], "the bundle is deleted in the sandbox"
    assert len(files.downloads) == 1
    path = tmp_path / "delivery.bundle"
    path.write_bytes(data)
    return path


async def test_bundle_and_push(origin: tuple[Path, Path, str], tmp_path: Path) -> None:
    root, work, base = origin
    path = await bundle(origin, tmp_path)
    commit = git(work, "rev-parse", "HEAD")

    outcome = await push_bundle(
        path, repository="acme/web", base_sha=base, branch="codefactory/hello-1", token=None, git_url=str(root)
    )
    remote = root / "acme" / "web.git"
    assert (outcome.commit_sha, outcome.already_there) == (commit, False)
    assert git(remote, "rev-parse", "refs/heads/codefactory/hello-1") == commit
    assert git(remote, "rev-parse", "refs/heads/main") == base, "the base branch is untouched"

    again = await push_bundle(
        path, repository="acme/web", base_sha=base, branch="codefactory/hello-1", token=None, git_url=str(root)
    )
    assert again.already_there is True


async def test_push_refuses_an_existing_branch_with_other_commits(
    origin: tuple[Path, Path, str], tmp_path: Path
) -> None:
    root, _, base = origin
    path = await bundle(origin, tmp_path)
    remote = root / "acme" / "web.git"
    git(remote, "update-ref", "refs/heads/codefactory/hello-1", git(remote, "rev-parse", "main~1"))
    with pytest.raises(RepoError) as caught:
        await push_bundle(
            path, repository="acme/web", base_sha=base, branch="codefactory/hello-1", token=None, git_url=str(root)
        )
    assert caught.value.code == "branch_exists"
    assert git(remote, "rev-parse", "refs/heads/codefactory/hello-1") == git(remote, "rev-parse", "main~1")


async def test_push_rejects_wrong_base_and_missing_bundle(origin: tuple[Path, Path, str], tmp_path: Path) -> None:
    root, _, _ = origin
    path = await bundle(origin, tmp_path)
    first = git(root / "acme" / "web.git", "rev-parse", "main~1")
    with pytest.raises(RepoError) as caught:
        await push_bundle(
            path, repository="acme/web", base_sha=first, branch="codefactory/hello-1", token=None, git_url=str(root)
        )
    assert caught.value.code == "bundle_invalid"
    with pytest.raises(RepoError) as caught:
        await push_bundle(
            tmp_path / "nope.bundle",
            repository="acme/web",
            base_sha=first,
            branch="codefactory/hello-1",
            token=None,
            git_url=str(root),
        )
    assert caught.value.code == "bundle_missing"
    with pytest.raises(RepoError) as caught:
        await push_bundle(path, repository="acme/web", base_sha=first, branch="-f", token=None, git_url=str(root))
    assert caught.value.code == "bad_branch"


async def test_push_keeps_the_token_out_of_argv_and_cleans_up(
    origin: tuple[Path, Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _, base = origin
    path = await bundle(origin, tmp_path)
    calls: list[tuple[list[str], dict[str, str]]] = []
    temp_dirs: list[Path] = []
    real_run = subprocess.run
    real_mkdtemp = tempfile.mkdtemp

    def recording_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((list(args), dict(kwargs.get("env") or {})))
        return cast("subprocess.CompletedProcess[str]", real_run(args, **kwargs))

    def recording_mkdtemp(prefix: str) -> str:
        made = real_mkdtemp(prefix=prefix)
        temp_dirs.append(Path(made))
        return made

    monkeypatch.setattr(subprocess, "run", recording_run)
    monkeypatch.setattr(tempfile, "mkdtemp", recording_mkdtemp)
    await push_bundle(
        path,
        repository="acme/web",
        base_sha=base,
        branch="codefactory/hello-1",
        token=SecretStr(TOKEN),
        git_url=f"file://{root}",
    )
    assert calls
    header = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    for argv, env in calls:
        assert not any(TOKEN in a or header in a for a in argv), "the token never goes on a command line"
        assert env["GIT_CONFIG_NOSYSTEM"] == "1" and env["GIT_TERMINAL_PROMPT"] == "0"
        keys = {env[f"GIT_CONFIG_KEY_{n}"]: env[f"GIT_CONFIG_VALUE_{n}"] for n in range(int(env["GIT_CONFIG_COUNT"]))}
        assert keys[f"http.file://{root}/acme/web.git.extraHeader"] == f"Authorization: Basic {header}"
        assert keys["core.hooksPath"] == "/dev/null"
    assert not any("--force" in a or a.startswith("+") for argv, _ in calls for a in argv), "never forced"
    assert temp_dirs and not any(d.exists() for d in temp_dirs), "the temporary repository is removed"


async def test_push_failure_cleans_up_and_scrubs(origin: tuple[Path, Path, str], tmp_path: Path) -> None:
    _, _, base = origin
    path = await bundle(origin, tmp_path)
    before = matching(Path(tempfile.gettempdir()), "cf-push-*")
    with pytest.raises(RepoError) as caught:
        await push_bundle(
            path,
            repository="acme/missing",
            base_sha=base,
            branch="codefactory/hello-1",
            token=SecretStr(TOKEN),
            git_url=str(tmp_path / "remote"),
        )
    assert caught.value.code == "push_fetch_failed"
    assert TOKEN not in caught.value.message
    assert matching(Path(tempfile.gettempdir()), "cf-push-*") == before


async def test_bundle_size_cap(origin: tuple[Path, Path, str], tmp_path: Path) -> None:
    _, work, base = origin
    files = LocalFiles(work)
    await commit_change(files, workdir=str(work), branch="codefactory/big", message="m")
    with pytest.raises(RepoError) as caught:
        await bundle_change(
            files, workdir=str(work), base_sha=base, branch="codefactory/big", staging_dir=str(tmp_path), max_bytes=10
        )
    assert caught.value.code == "bundle_too_large"
    assert not matching(tmp_path, "cf-bundle-*")


# --- review finding 1: exactly the approved commit is bundled and pushed; finding 5: transient errors retry ------


async def test_bundle_refuses_a_branch_changed_after_the_commit(origin: tuple[Path, Path, str], tmp_path: Path) -> None:
    _, work, base = origin
    files = LocalFiles(work)
    branch = "codefactory/hello-2"
    approved = await commit_change(files, workdir=str(work), branch=branch, message="Add hello")
    (work / "evil.yml").write_text("on: push\n")  # what a prompt-injected check could do
    git(work, "add", "-A")
    git(work, "commit", "-q", "--amend", "--no-edit", "--no-verify")
    with pytest.raises(RepoError) as caught:
        await bundle_change(
            files, workdir=str(work), base_sha=base, branch=branch, staging_dir=str(tmp_path), expected_sha=approved
        )
    assert caught.value.code == "change_modified"


async def test_push_refuses_a_bundle_that_is_not_the_approved_commit(
    origin: tuple[Path, Path, str], tmp_path: Path
) -> None:
    root, _, base = origin
    path = await bundle(origin, tmp_path)
    with pytest.raises(RepoError) as caught:
        await push_bundle(
            path,
            repository="acme/web",
            base_sha=base,
            branch="codefactory/hello-1",
            token=None,
            git_url=str(root),
            expected_sha="f" * 40,
        )
    assert caught.value.code == "change_modified"
    assert "codefactory/hello-1" not in git(root / "acme" / "web.git", "branch", "--list")


def test_network_failures_are_retryable() -> None:
    from codefactory.repo.delivery import _transient  # pyright: ignore[reportPrivateUsage]

    assert _transient("fatal: unable to access 'https://github.com/a/b.git/': Could not resolve host: github.com")
    assert _transient("error: RPC failed; HTTP 502 curl 22 The requested URL returned error: 502")
    assert not _transient("! [rejected] codefactory/x -> codefactory/x (non-fast-forward)")
