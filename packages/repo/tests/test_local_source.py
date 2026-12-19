"""LocalRepoSource: copying in, exclusions, limits, symlinks and the baseline commit (brief §4.3, §6 test 5)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from codefactory.contracts import LocalRepoSource as LocalRepoSourceSpec
from codefactory.core import RepoError
from codefactory.repo import BASELINE_MESSAGE, LocalRepoSource, RepoSource, SandboxFiles, repo_source_for
from codefactory.repo.local import iter_repo_entries

from .fake_files import LocalFiles


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],  # noqa: S607
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def write(root: Path, rel: str, text: str = "x\n") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    write(root, "README.md", "# demo\n")
    write(root, "src/app.js", "console.log('hi')\n")
    write(root, "node_modules/left-pad/index.js")
    write(root, "src/deep/node_modules/x.js")
    write(root, ".venv/bin/python")
    write(root, "debug.log")
    return root


@pytest.fixture
def sandbox(tmp_path: Path) -> tuple[LocalFiles, Path, Path]:
    workdir = tmp_path / "sandbox" / "workspace" / "project"
    staging = tmp_path / "sandbox" / "tmp"
    return LocalFiles(workdir), workdir, staging


def files_in(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if ".git" not in p.relative_to(root).parts}


async def test_copies_with_default_exclusions(repo: Path, sandbox: tuple[LocalFiles, Path, Path]) -> None:
    files, workdir, staging = sandbox
    source = LocalRepoSource(repo, staging_dir=str(staging))
    baseline = await source.materialize(files, workdir=str(workdir))

    copied = files_in(workdir)
    assert "README.md" in copied
    assert "src/app.js" in copied
    assert "debug.log" in copied
    assert not any("node_modules" in p or ".venv" in p for p in copied)
    assert baseline.workdir == str(workdir)
    assert list(staging.iterdir()) == [], "the uploaded archive is deleted after extraction"
    assert files.uploads[0].startswith(str(staging))


async def test_custom_glob_exclusions(repo: Path, sandbox: tuple[LocalFiles, Path, Path]) -> None:
    files, workdir, staging = sandbox
    source = LocalRepoSource(repo, exclude=["*.log", "deep"], staging_dir=str(staging))
    await source.materialize(files, workdir=str(workdir))
    copied = files_in(workdir)
    assert "debug.log" not in copied
    assert "src/deep" not in copied
    assert "node_modules/left-pad/index.js" in copied, "custom excludes replace the defaults"


async def test_size_limit(repo: Path, sandbox: tuple[LocalFiles, Path, Path]) -> None:
    files, workdir, staging = sandbox
    write(repo, "big.bin", "y" * 5000)
    with pytest.raises(RepoError) as caught:
        await LocalRepoSource(repo, max_bytes=4000, staging_dir=str(staging)).materialize(files, workdir=str(workdir))
    assert caught.value.code == "repo_too_large"
    assert files.uploads == [], "nothing is uploaded when the limit is hit"


async def test_excluded_files_do_not_count_towards_the_limit(
    repo: Path, sandbox: tuple[LocalFiles, Path, Path]
) -> None:
    files, workdir, staging = sandbox
    write(repo, "node_modules/huge.bin", "y" * 50_000)
    await LocalRepoSource(repo, max_bytes=10_000, staging_dir=str(staging)).materialize(files, workdir=str(workdir))


async def test_symlinks(repo: Path, tmp_path: Path, sandbox: tuple[LocalFiles, Path, Path]) -> None:
    files, workdir, staging = sandbox
    secret = write(tmp_path, "outside/secret.txt", "do not copy\n")
    os.symlink(secret, repo / "leak.txt")
    os.symlink(secret.parent, repo / "leakdir")
    os.symlink("../../etc", repo / "src" / "escape")
    os.symlink("README.md", repo / "readme-link.md")
    os.symlink("src", repo / "src-link")

    await LocalRepoSource(repo, staging_dir=str(staging)).materialize(files, workdir=str(workdir))

    assert not (workdir / "leak.txt").exists() and not (workdir / "leak.txt").is_symlink()
    assert not (workdir / "leakdir").is_symlink()
    assert not (workdir / "src" / "escape").is_symlink()
    assert (workdir / "readme-link.md").is_symlink()
    assert (workdir / "readme-link.md").read_text() == "# demo\n"
    assert (workdir / "src-link").is_symlink()
    copied = [p for p in workdir.rglob("*") if p.is_file() and ".git" not in p.relative_to(workdir).parts]
    assert all(b"do not copy" not in p.read_bytes() for p in copied)


def test_iter_reports_skipped_links(repo: Path, tmp_path: Path) -> None:
    os.symlink(tmp_path, repo / "out")
    skipped: list[Path] = []
    entries = [rel for _, rel in iter_repo_entries(repo, ["node_modules"], on_skip=skipped.append)]
    assert skipped == [repo / "out"]
    assert entries.index("src") < entries.index("src/app.js"), "parents come before children"


async def test_baseline_without_git(repo: Path, sandbox: tuple[LocalFiles, Path, Path]) -> None:
    files, workdir, staging = sandbox
    baseline = await LocalRepoSource(repo, staging_dir=str(staging)).materialize(files, workdir=str(workdir))
    assert baseline.had_git is False
    assert len(baseline.baseline_sha) == 40
    assert git(workdir, "rev-parse", "HEAD").strip() == baseline.baseline_sha
    assert git(workdir, "log", "--format=%s %an").strip() == f"{BASELINE_MESSAGE} Code Factory"
    assert git(workdir, "status", "--porcelain") == ""
    assert not (repo / ".git").exists(), "the source directory is never touched"


async def test_baseline_with_existing_git_keeps_history_and_dirty_changes(
    repo: Path, sandbox: tuple[LocalFiles, Path, Path]
) -> None:
    files, workdir, staging = sandbox
    git(repo, "init", "-q")
    git(repo, "add", "README.md")
    git(repo, "commit", "-q", "-m", "first")
    original = git(repo, "rev-parse", "HEAD").strip()
    write(repo, "src/app.js", "console.log('changed')\n")

    baseline = await LocalRepoSource(repo, staging_dir=str(staging)).materialize(files, workdir=str(workdir))

    assert baseline.had_git is True
    assert git(workdir, "rev-parse", "HEAD~1").strip() == original
    assert git(workdir, "show", "HEAD:src/app.js") == "console.log('changed')\n"
    assert git(workdir, "status", "--porcelain") == ""
    assert git(repo, "rev-parse", "HEAD").strip() == original, "the source repository is unchanged"


async def test_repo_hooks_do_not_run(repo: Path, sandbox: tuple[LocalFiles, Path, Path]) -> None:
    files, workdir, staging = sandbox
    git(repo, "init", "-q")
    hook = write(repo, ".git/hooks/post-commit", f"#!/bin/sh\ntouch {workdir}/HOOK_RAN\n")
    hook.chmod(0o755)
    await LocalRepoSource(repo, staging_dir=str(staging)).materialize(files, workdir=str(workdir))
    assert not (workdir / "HOOK_RAN").exists()


async def test_git_file_pointer_is_treated_as_no_git(repo: Path, sandbox: tuple[LocalFiles, Path, Path]) -> None:
    files, workdir, staging = sandbox
    write(repo, ".git", "gitdir: /somewhere/on/the/host/.git/worktrees/x\n")
    baseline = await LocalRepoSource(repo, staging_dir=str(staging)).materialize(files, workdir=str(workdir))
    assert baseline.had_git is False
    assert (workdir / ".git").is_dir()


def bad_path(kind: str, tmp: Path) -> Path:
    if kind == "missing":
        return tmp / "missing"
    if kind == "file":
        return write(tmp, "file.txt")
    return Path("relative/path")


@pytest.mark.parametrize(
    ("kind", "code"),
    [("missing", "repo_not_found"), ("file", "repo_not_a_directory"), ("relative", "repo_path_not_absolute")],
)
async def test_bad_paths(tmp_path: Path, sandbox: tuple[LocalFiles, Path, Path], kind: str, code: str) -> None:
    files, workdir, _ = sandbox
    with pytest.raises(RepoError) as caught:
        await LocalRepoSource(bad_path(kind, tmp_path)).materialize(files, workdir=str(workdir))
    assert caught.value.code == code


async def test_unpack_failure(repo: Path, sandbox: tuple[LocalFiles, Path, Path], tmp_path: Path) -> None:
    files, _, staging = sandbox
    blocker = write(tmp_path, "blocker", "a file where the workdir should be")
    with pytest.raises(RepoError) as caught:
        await LocalRepoSource(repo, staging_dir=str(staging)).materialize(files, workdir=str(blocker / "project"))
    assert caught.value.code == "repo_copy_failed"
    assert list(staging.iterdir()) == []


def test_factory_and_protocols(repo: Path, tmp_path: Path) -> None:
    source: RepoSource = repo_source_for(LocalRepoSourceSpec(path=str(repo), exclude=["dist"]))
    assert isinstance(source, LocalRepoSource)
    assert source.exclude == ("dist",)
    files: SandboxFiles = LocalFiles(tmp_path)
    assert files.workdir == str(tmp_path)


# --- review fixes: absolute links inside the repo, unreadable files, glob-excluded .git ---------------------------


def test_absolute_link_inside_the_repo_becomes_relative(tmp_path: Path) -> None:
    import tarfile

    from codefactory.repo.local import build_archive

    root = tmp_path / "repo"
    (root / "docs").mkdir(parents=True)
    (root / "a.txt").write_text("a")
    (root / "docs" / "abs_link").symlink_to((root / "a.txt").resolve())
    archive = tmp_path / "out.tar.gz"
    build_archive(root.resolve(), archive, exclude=())
    with tarfile.open(archive) as tar:
        link = tar.getmember("docs/abs_link")
    assert link.issym() and link.linkname == "../a.txt"
    assert str(tmp_path) not in link.linkname


def test_unreadable_file_is_a_repo_error(tmp_path: Path) -> None:
    import os

    from codefactory.core import RepoError
    from codefactory.repo.local import build_archive

    if os.geteuid() == 0:
        pytest.skip("root can read everything")
    root = tmp_path / "repo"
    root.mkdir()
    secret = root / "locked.txt"
    secret.write_text("x")
    secret.chmod(0)
    try:
        with pytest.raises(RepoError) as caught:
            build_archive(root, tmp_path / "out.tar.gz", exclude=())
        assert caught.value.code == "repo_unreadable" and "locked.txt" in caught.value.message
    finally:
        secret.chmod(0o600)


def test_unreadable_directory_is_a_repo_error_not_a_silent_skip(tmp_path: Path) -> None:
    import os

    from codefactory.core import RepoError
    from codefactory.repo.local import build_archive

    if os.geteuid() == 0:
        pytest.skip("root can read everything")
    root = tmp_path / "repo"
    (root / "sealed").mkdir(parents=True)
    (root / "sealed").chmod(0)
    try:
        with pytest.raises(RepoError) as caught:
            build_archive(root, tmp_path / "out.tar.gz", exclude=())
        assert caught.value.code == "repo_unreadable"
    finally:
        (root / "sealed").chmod(0o700)


async def test_glob_excluded_git_counts_as_no_git(repo: Path, sandbox: tuple[LocalFiles, Path, Path]) -> None:
    files, workdir, staging = sandbox
    git(repo, "init", "-q")
    source = LocalRepoSource(repo, exclude=(".*",), staging_dir=str(staging))
    baseline = await source.materialize(files, workdir=str(workdir))
    assert baseline.had_git is False  # .git was not copied, so a fresh repository is initialised
    assert (workdir / ".git").is_dir()
