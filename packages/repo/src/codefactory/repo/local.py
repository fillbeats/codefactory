"""``LocalRepoSource``: copy a directory on this machine into the sandbox (brief §4.3).

The repository's content is untrusted. Nothing from it runs here: this module only reads files and builds an
archive. Extraction and git run inside the sandbox.
"""

from __future__ import annotations

import asyncio
import fnmatch
import os
import re
import shlex
import tarfile
import tempfile
import uuid
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from codefactory.contracts import DEFAULT_REPO_EXCLUDES, RepoSourceSpec
from codefactory.contracts import GitHubRepoSource as GitHubRepoSourceSpec
from codefactory.contracts import LocalRepoSource as LocalRepoSourceSpec
from codefactory.core import RepoError, get_logger
from codefactory.repo.base import CommandOutcome, RepoBaseline, RepoSource, SandboxFiles

log = get_logger(__name__)

MAX_REPO_BYTES = 200 * 1024 * 1024
BASELINE_MESSAGE = "codefactory: baseline"
STAGING_DIR = "/tmp"  # noqa: S108 - a path inside the sandbox, not on this machine
COMMAND_TIMEOUT_S = 300
_SHA = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")

# Git options for the baseline commit. The repository's own config and hooks must not change what it records: no
# hooks (core.hooksPath), no signing, a fixed identity in case the image has none.
_GIT = (
    "GIT_CONFIG_GLOBAL=/dev/null git -c core.hooksPath=/dev/null -c commit.gpgsign=false"
    " -c user.name='Code Factory' -c user.email=codefactory@localhost"
)


@dataclass(frozen=True, slots=True)
class ArchiveStats:
    files: int
    bytes: int
    skipped_symlinks: int


def _excluded(name: str, patterns: Sequence[str]) -> bool:
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)


def _inside(root: Path, link: Path) -> bool:
    """Whether a symlink's target stays inside the repository (also through chains of links)."""
    try:
        target = (link.parent / os.readlink(link)).resolve()
    except (OSError, RuntimeError):
        return False
    return target == root or root in target.parents


def iter_repo_entries(
    root: Path, exclude: Sequence[str], *, on_skip: Callable[[Path], None] | None = None
) -> Iterator[tuple[Path, str]]:
    """Every path to archive, as (absolute path, path relative to root), parents before children.

    Skips names matching ``exclude`` at any depth, symlinks that point outside the repository, ``.git`` *files*
    (worktree and submodule pointers to paths on this machine, useless in the sandbox) and special files.
    Directories are never followed through symlinks. ``on_skip`` is called for each outside-pointing symlink.
    """

    def skip(path: Path) -> None:
        if on_skip is not None:
            on_skip(path)

    def unreadable(error: OSError) -> None:
        raise RepoError("repo_unreadable", f"Cannot read {error.filename} in the repository: {error.strerror}.")

    for current, dirnames, filenames in os.walk(root, followlinks=False, onerror=unreadable):
        here = Path(current)
        dirnames.sort()
        kept: list[str] = []
        for name in dirnames:
            path = here / name
            if _excluded(name, exclude):
                continue
            if path.is_symlink():
                if _inside(root, path):
                    yield path, path.relative_to(root).as_posix()
                else:
                    skip(path)
                continue  # never descend through a symlink
            kept.append(name)
            yield path, path.relative_to(root).as_posix()
        dirnames[:] = kept
        for name in sorted(filenames):
            path = here / name
            if _excluded(name, exclude) or (name == ".git" and not path.is_symlink()):
                continue
            if path.is_symlink():
                if _inside(root, path):
                    yield path, path.relative_to(root).as_posix()
                else:
                    skip(path)
                continue
            if path.is_file():
                yield path, path.relative_to(root).as_posix()


def build_archive(
    root: Path, destination: Path, *, exclude: Sequence[str], max_bytes: int = MAX_REPO_BYTES
) -> ArchiveStats:
    """Write ``root`` as a tar.gz to ``destination``. Raises ``RepoError(repo_too_large)`` past ``max_bytes``.

    Synchronous: call it in a thread.
    """
    total = files = 0
    skipped: list[Path] = []

    def anonymous(info: tarfile.TarInfo) -> tarfile.TarInfo:
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        return info

    with tarfile.open(destination, mode="w:gz", compresslevel=6) as archive:
        for path, rel in iter_repo_entries(root, exclude, on_skip=skipped.append):
            try:
                if not path.is_symlink() and path.is_file():
                    total += path.stat().st_size
                    files += 1
                    if total > max_bytes:
                        raise RepoError(
                            "repo_too_large",
                            f"The repository is larger than {max_bytes // (1024 * 1024)} MB after exclusions. "
                            "Exclude build output or large assets.",
                        )
                info = archive.gettarinfo(path, arcname=rel)
                if info.issym() and os.path.isabs(info.linkname):
                    # An absolute link to a file inside the repo (checked by iter_repo_entries) would point at this
                    # machine's path in the sandbox, and reveal it. Point it relatively at the final target.
                    info.linkname = os.path.relpath((path.parent / info.linkname).resolve(), path.parent)
                info = anonymous(info)
                if info.isreg():
                    with path.open("rb") as handle:
                        archive.addfile(info, handle)
                else:
                    archive.addfile(info)
            except OSError as error:
                raise RepoError("repo_unreadable", f"Cannot read {rel} in the repository: {error.strerror}.") from error
    return ArchiveStats(files=files, bytes=total, skipped_symlinks=len(skipped))


class LocalRepoSource:
    """A directory on the machine running the runner, copied into the sandbox as a tar.gz."""

    def __init__(
        self,
        path: str | Path,
        *,
        exclude: Sequence[str] = DEFAULT_REPO_EXCLUDES,
        max_bytes: int = MAX_REPO_BYTES,
        staging_dir: str = STAGING_DIR,
    ) -> None:
        self.path = Path(path)
        self.exclude = tuple(exclude)
        self.max_bytes = max_bytes
        self.staging_dir = staging_dir

    @classmethod
    def from_spec(cls, spec: LocalRepoSourceSpec) -> LocalRepoSource:
        return cls(spec.path, exclude=spec.exclude)

    def _check_path(self) -> Path:
        if not self.path.is_absolute():
            raise RepoError("repo_path_not_absolute", f"The repository path must be absolute: {self.path}")
        if not self.path.exists():
            raise RepoError("repo_not_found", f"No such directory: {self.path}")
        if not self.path.is_dir():
            raise RepoError("repo_not_a_directory", f"Not a directory: {self.path}")
        return self.path.resolve()

    async def materialize(self, target: SandboxFiles, *, workdir: str) -> RepoBaseline:
        root = self._check_path()
        git_dir = root / ".git"
        had_git = git_dir.is_dir() and not git_dir.is_symlink() and not _excluded(".git", self.exclude)
        remote_archive = f"{self.staging_dir.rstrip('/')}/cf-repo-{uuid.uuid4().hex}.tar.gz"

        local = await asyncio.to_thread(_temporary_file)
        try:
            stats = await asyncio.to_thread(build_archive, root, local, exclude=self.exclude, max_bytes=self.max_bytes)
            await target.upload(local, remote_archive)
        finally:
            await asyncio.to_thread(local.unlink, missing_ok=True)

        quoted_dir, quoted_archive = shlex.quote(workdir), shlex.quote(remote_archive)
        extracted = await target.execute(
            f"mkdir -p {quoted_dir} && tar -xzf {quoted_archive} -C {quoted_dir} --no-same-owner; "
            f"status=$?; rm -f {quoted_archive}; exit $status",
            cwd="/",
            timeout_s=COMMAND_TIMEOUT_S,
        )
        _require(extracted, "repo_copy_failed", "Could not unpack the repository in the sandbox.")
        log.info("repo_copied", files=stats.files, bytes=stats.bytes, skipped_symlinks=stats.skipped_symlinks)

        baseline_sha = await record_baseline(target, workdir=workdir, had_git=had_git)
        return RepoBaseline(workdir=workdir, baseline_sha=baseline_sha, had_git=had_git)


async def record_baseline(target: SandboxFiles, *, workdir: str, had_git: bool) -> str:
    """Commit the working tree as ``codefactory: baseline`` (initialising git first if needed) and return its SHA."""
    init = "" if had_git else f"{_GIT} init -q && "
    committed = await target.execute(
        f"{init}{_GIT} add -A && {_GIT} commit -q --allow-empty --no-verify -m {shlex.quote(BASELINE_MESSAGE)}",
        cwd=workdir,
        timeout_s=COMMAND_TIMEOUT_S,
    )
    _require(committed, "baseline_failed", "Could not record the repository baseline in the sandbox.")
    head = await target.execute(f"{_GIT} rev-parse HEAD", cwd=workdir, timeout_s=60)
    _require(head, "baseline_failed", "Could not read the baseline commit.")
    sha = head.stdout.strip()
    if not _SHA.match(sha):
        raise RepoError("baseline_failed", "The baseline commit id looks wrong.")
    return sha


def _require(outcome: CommandOutcome, code: str, message: str) -> None:
    if outcome.exit_code == 0 and not outcome.timed_out:
        return
    detail = (outcome.stderr or outcome.stdout).strip().splitlines()[-3:]
    suffix = f" ({' / '.join(detail)})" if detail else ""
    raise RepoError(code, f"{message}{suffix}"[:500])


def _temporary_file() -> Path:
    handle, name = tempfile.mkstemp(prefix="cf-repo-", suffix=".tar.gz")
    os.close(handle)
    return Path(name)


def repo_source_for(spec: RepoSourceSpec) -> RepoSource:
    """The ``RepoSourceFactory`` the runner uses: a ``RepoSource`` for a ``TaskSpec.repo``."""
    match spec:
        case LocalRepoSourceSpec():
            return LocalRepoSource.from_spec(spec)
        case GitHubRepoSourceSpec():
            raise RepoError(
                "github_needs_broker", "GitHub repositories need a GitTokenProvider: use a factory that has one."
            )
