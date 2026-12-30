"""GitHubRepoSource and RepoSources: clone, baseline and credentials (D-16), with a local remote and LocalFiles."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import pytest
from pydantic import SecretStr

from codefactory.contracts import GitHubRepoSource as GitHubRepoSourceSpec
from codefactory.contracts import LocalRepoSource as LocalRepoSourceSpec
from codefactory.core import RepoError
from codefactory.repo import GitHubRepoSource, GitToken, LocalRepoSource, RepoSources
from codefactory.repo.github import askpass_script
from codefactory.repo.gitutil import EMPTY_TREE, FIRST_COMMIT

from .fake_files import LocalFiles

TOKEN = "ghs_clonetokenfortestsonly0000000000"  # noqa: S105 - test value


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],  # noqa: S607
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


class Tokens:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str, str]] = []

    async def repo_token(
        self, *, user_id: str, connection_id: str, repository: str, access: Literal["pull", "push"]
    ) -> GitToken:
        self.calls.append((user_id, connection_id, repository, access))
        return GitToken(token=SecretStr(TOKEN), expires_at=datetime.now(UTC) + timedelta(hours=1))


@pytest.fixture
def remote_root(tmp_path: Path) -> Path:
    """``<root>/acme/web.git`` with branches main (default) and develop."""
    root = tmp_path / "remote"
    work = tmp_path / "seed"
    work.mkdir()
    git(work, "init", "-q", "-b", "main")
    (work / "README.md").write_text("# web\n")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "first")
    git(work, "switch", "-q", "-c", "develop")
    (work / "DEV.md").write_text("dev\n")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "dev")
    git(work, "switch", "-q", "main")
    (root / "acme").mkdir(parents=True)
    git(tmp_path, "clone", "-q", "--bare", str(work), str(root / "acme" / "web.git"))
    return root


def spec(**kw: object) -> GitHubRepoSourceSpec:
    base: dict[str, object] = {"repository": "acme/web", "user_id": "u-1", "connection_id": "c-1"}
    base.update(kw)
    return GitHubRepoSourceSpec.model_validate(base)


def source(remote_root: Path, tmp_path: Path, tokens: Tokens, **kw: object) -> GitHubRepoSource:
    secrets = tmp_path / "sbx-tmp"
    secrets.mkdir(exist_ok=True)
    return GitHubRepoSource(spec(**kw), tokens=tokens, git_url=f"file://{remote_root}", secret_root=str(secrets))


async def test_clones_the_default_branch_and_uses_head_as_baseline(remote_root: Path, tmp_path: Path) -> None:
    tokens = Tokens()
    files = LocalFiles(tmp_path / "ws")
    workdir = tmp_path / "ws" / "project"
    baseline = await source(remote_root, tmp_path, tokens).materialize(files, workdir=str(workdir))

    assert tokens.calls == [("u-1", "c-1", "acme/web", "pull")]
    assert baseline.had_git is True
    assert baseline.branch == "main"
    assert baseline.baseline_sha == git(remote_root / "acme" / "web.git", "rev-parse", "main")
    assert git(workdir, "rev-parse", "HEAD") == baseline.baseline_sha
    assert git(workdir, "log", "--format=%s") == "first", "no extra baseline commit"
    assert (workdir / "README.md").is_file()

    # D-16: the token went in only as a file, never on a command line, and nothing is left behind
    assert not any(TOKEN in command for command in files.commands)
    assert list((tmp_path / "sbx-tmp").iterdir()) == []
    assert TOKEN not in git(workdir, "remote", "get-url", "origin")
    assert TOKEN not in (workdir / ".git" / "config").read_text()
    token_uploads = [u for u in files.uploads if u.endswith("/token")]
    assert len(token_uploads) == 1 and "/cf-git-" in token_uploads[0]
    clone = next(c for c in files.commands if " clone " in c)
    assert "GIT_ASKPASS=" in clone and "GIT_TERMINAL_PROMPT=0" in clone
    assert "--depth 50" in clone


async def test_clones_the_requested_base_branch(remote_root: Path, tmp_path: Path) -> None:
    files = LocalFiles(tmp_path / "ws")
    workdir = tmp_path / "ws" / "project"
    baseline = await source(remote_root, tmp_path, Tokens(), base_branch="develop").materialize(
        files, workdir=str(workdir)
    )
    assert baseline.branch == "develop"
    assert (workdir / "DEV.md").is_file()


async def test_continues_on_an_existing_work_branch(remote_root: Path, tmp_path: Path) -> None:
    """1.7.0: a branch the work continues on (a pull request's) is cloned when it exists on GitHub."""
    files = LocalFiles(tmp_path / "ws")
    workdir = tmp_path / "ws" / "project"
    baseline = await source(remote_root, tmp_path, Tokens(), work_branch="develop").materialize(
        files, workdir=str(workdir)
    )
    assert baseline.branch == "develop"
    assert baseline.baseline_sha == git(remote_root / "acme" / "web.git", "rev-parse", "develop")
    assert (workdir / "DEV.md").is_file()
    listing = next(c for c in files.commands if " ls-remote " in c)
    assert "GIT_ASKPASS=" in listing and TOKEN not in listing
    assert list((tmp_path / "sbx-tmp").iterdir()) == []


async def test_a_missing_work_branch_starts_from_the_base(remote_root: Path, tmp_path: Path) -> None:
    files = LocalFiles(tmp_path / "ws")
    workdir = tmp_path / "ws" / "project"
    baseline = await source(remote_root, tmp_path, Tokens(), work_branch="feature/new").materialize(
        files, workdir=str(workdir)
    )
    assert baseline.branch == "main"
    assert not (workdir / "DEV.md").exists()


async def test_failed_clone_still_removes_the_credentials(remote_root: Path, tmp_path: Path) -> None:
    files = LocalFiles(tmp_path / "ws")
    with pytest.raises(RepoError) as caught:
        await source(remote_root, tmp_path, Tokens(), base_branch="no-such-branch").materialize(
            files, workdir=str(tmp_path / "ws" / "project")
        )
    assert caught.value.code == "clone_failed"
    assert TOKEN not in caught.value.message
    assert list((tmp_path / "sbx-tmp").iterdir()) == []


async def test_cleanup_failure_stops_the_run(remote_root: Path, tmp_path: Path) -> None:
    class NoRemove(LocalFiles):
        async def execute(self, command: str, *, cwd: str | None = None, timeout_s: float = 600):  # type: ignore[override]
            if command.startswith("rm -rf"):
                raise OSError("sandbox gone")
            return await super().execute(command, cwd=cwd, timeout_s=timeout_s)

    with pytest.raises(RepoError) as caught:
        await source(remote_root, tmp_path, Tokens()).materialize(
            NoRemove(tmp_path / "ws"), workdir=str(tmp_path / "ws" / "project")
        )
    assert caught.value.code == "clone_secret_cleanup_failed"


async def test_askpass_script_answers_user_name_and_token(tmp_path: Path) -> None:
    token_file = tmp_path / "token"
    token_file.write_text(TOKEN)
    script = tmp_path / "askpass"
    script.write_bytes(askpass_script(str(token_file)))
    script.chmod(0o700)

    def ask(prompt: str) -> str:
        return subprocess.run([str(script), prompt], capture_output=True, text=True, check=True).stdout.strip()  # noqa: S603

    assert ask("Username for 'https://github.com': ") == "x-access-token"
    assert ask("Password for 'https://x-access-token@github.com': ") == TOKEN


def test_refuses_credentials_in_the_git_url_and_bad_names() -> None:
    with pytest.raises(RepoError) as caught:
        GitHubRepoSource(spec(), tokens=Tokens(), git_url="https://user:pw@github.com")
    assert caught.value.code == "bad_git_url"
    with pytest.raises(RepoError):
        GitHubRepoSource(spec(), tokens=Tokens(), git_url="ext::sh -c touch% /tmp/pwned")
    assert GitHubRepoSource(spec(), tokens=Tokens()).remote == "https://github.com/acme/web.git"


def test_repo_sources_factory() -> None:
    factory = RepoSources(Tokens(), git_url="https://github.example")
    github = factory(spec())
    assert isinstance(github, GitHubRepoSource)
    assert github.remote == "https://github.example/acme/web.git"
    assert isinstance(factory(LocalRepoSourceSpec(path="/repos/x")), LocalRepoSource)


def advance(root: Path, tmp_path: Path, branch: str, files: dict[str, str], name: str) -> str:
    """Push a commit with ``files`` onto ``branch`` of the remote; returns its id."""
    work = tmp_path / f"push-{name}"
    git(tmp_path, "clone", "-q", "--branch", branch, str(root / "acme" / "web.git"), str(work))
    for rel, text in files.items():
        (work / rel).write_text(text)
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", name)
    git(work, "push", "-q", "origin", branch)
    return git(work, "rev-parse", "HEAD")


async def test_continuing_on_a_work_branch_fetches_its_base_too(remote_root: Path, tmp_path: Path) -> None:
    """Both "resolve the merge conflicts of PR #6" tasks failed: the clone held only the PR's branch, and the agent
    has no access to fetch the base. Now the base (here the default branch, as none is named) comes along."""
    main_tip = advance(remote_root, tmp_path, "main", {"MAIN.md": "main moved on\n"}, "main-moved")
    files = LocalFiles(tmp_path / "ws")
    workdir = tmp_path / "ws" / "project"
    baseline = await source(remote_root, tmp_path, Tokens(), work_branch="develop").materialize(
        files, workdir=str(workdir)
    )
    assert baseline.branch == "develop"
    assert (baseline.base_branch, baseline.base_tip) == ("main", main_tip)
    assert git(workdir, "rev-parse", "refs/remotes/origin/main") == main_tip
    assert git(workdir, "merge-base", "HEAD", "origin/main")  # history enough to merge
    git(workdir, "merge", "--no-commit", "origin/main")  # what the agent does; no network needed
    assert (workdir / "MAIN.md").is_file()
    fetches = [c for c in files.commands if " fetch " in c]
    assert fetches and all("GIT_ASKPASS=" in c and TOKEN not in c for c in fetches)
    assert list((tmp_path / "sbx-tmp").iterdir()) == [], "the token is gone before the agent starts"


async def test_a_base_deeper_than_the_clone_is_deepened(remote_root: Path, tmp_path: Path) -> None:
    for n in range(4):
        advance(remote_root, tmp_path, "main", {"MAIN.md": f"main {n}\n"}, f"main-{n}")
        advance(remote_root, tmp_path, "develop", {"DEV.md": f"dev {n}\n"}, f"dev-{n}")
    secrets = tmp_path / "sbx-tmp"
    secrets.mkdir(exist_ok=True)
    shallow = GitHubRepoSource(
        spec(base_branch="main", work_branch="develop"),
        tokens=Tokens(),
        git_url=f"file://{remote_root}",
        secret_root=str(secrets),
        depth=2,
    )
    files = LocalFiles(tmp_path / "ws")
    workdir = tmp_path / "ws" / "project"
    baseline = await shallow.materialize(files, workdir=str(workdir))
    assert baseline.base_tip == git(remote_root / "acme" / "web.git", "rev-parse", "main")
    assert git(workdir, "merge-base", "HEAD", "origin/main")
    assert any("--deepen=" in c for c in files.commands)


async def test_a_base_that_cannot_be_fetched_does_not_stop_the_task(remote_root: Path, tmp_path: Path) -> None:
    files = LocalFiles(tmp_path / "ws")
    workdir = tmp_path / "ws" / "project"
    baseline = await source(remote_root, tmp_path, Tokens(), base_branch="gone", work_branch="develop").materialize(
        files, workdir=str(workdir)
    )
    assert baseline.branch == "develop"
    assert (baseline.base_branch, baseline.base_tip) == (None, None)
    assert list((tmp_path / "sbx-tmp").iterdir()) == []


async def test_starting_from_the_base_fetches_nothing_more(remote_root: Path, tmp_path: Path) -> None:
    files = LocalFiles(tmp_path / "ws")
    baseline = await source(remote_root, tmp_path, Tokens(), work_branch="feature/new").materialize(
        files, workdir=str(tmp_path / "ws" / "project")
    )
    assert (baseline.base_branch, baseline.base_tip) == (None, None)
    assert not any(" fetch " in c for c in files.commands)


@pytest.fixture
def new_repository(tmp_path: Path) -> Path:
    """``<root>/acme/web.git`` as GitHub makes it: no branch, no commit."""
    root = tmp_path / "remote"
    (root / "acme").mkdir(parents=True)
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(root / "acme" / "web.git"))
    return root


@pytest.mark.parametrize(
    ("asked", "branch"),
    [
        ({}, "main"),
        ({"base_branch": "main"}, "main"),
        ({"base_branch": "trunk"}, "trunk"),
        ({"work_branch": "x"}, "main"),
    ],
)
async def test_an_empty_repository_gets_a_first_commit(
    new_repository: Path, tmp_path: Path, asked: dict[str, str], branch: str
) -> None:
    """The first thing somebody does with a new repository: "build me ... in it". It failed with "Could not read the
    cloned commit"."""
    work = tmp_path / "project"
    files = LocalFiles(work)
    baseline = await source(new_repository, tmp_path, Tokens(), **asked).materialize(files, workdir=str(work))
    assert (baseline.baseline_sha, baseline.branch, baseline.empty) == (FIRST_COMMIT, branch, True)
    assert git(work, "status", "--porcelain") == "" and git(work, "ls-files") == ""
    assert git(work, "log", "--format=%H %an %s") == f"{FIRST_COMMIT} Code Factory Initial commit"
    assert git(work, "show", "-s", "--format=%T", "HEAD") == EMPTY_TREE
    assert list((tmp_path / "sbx-tmp").iterdir()) == [], "the token is gone"


async def test_a_repository_whose_default_branch_is_gone_is_not_empty(remote_root: Path, tmp_path: Path) -> None:
    remote = remote_root / "acme" / "web.git"
    git(remote, "symbolic-ref", "HEAD", "refs/heads/gone")
    work = tmp_path / "project"
    with pytest.raises(RepoError, match="cloned commit"):
        await source(remote_root, tmp_path, Tokens()).materialize(LocalFiles(work), workdir=str(work))
    with pytest.raises(RepoError, match="Could not clone acme/web"):
        await source(remote_root, tmp_path, Tokens(), base_branch="nope").materialize(
            LocalFiles(work), workdir=str(tmp_path / "other")
        )
