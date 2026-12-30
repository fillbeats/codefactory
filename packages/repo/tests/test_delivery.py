"""Delivery helpers: names, commit_change and bundle_change (LocalFiles), push_bundle into local bare repositories."""

from __future__ import annotations

import base64
import subprocess
import tempfile
from dataclasses import dataclass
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
    merged_parent,
    push_bundle,
)
from codefactory.repo.delivery import (
    PushOutcome,
    _git_env,  # pyright: ignore[reportPrivateUsage]
    bundle_prerequisites,
    refusal,
)
from codefactory.repo.github import _begin  # pyright: ignore[reportPrivateUsage]
from codefactory.repo.gitutil import FIRST_COMMIT

from .fake_files import LocalFiles

TOKEN = "ghs_pushtokenfortestsonly000000000000"  # noqa: S105 - test value


IDENTITY = ("-c", "user.name=t", "-c", "user.email=t@t")


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603
        ["git", *IDENTITY, "-c", "commit.gpgsign=false", *args],  # noqa: S607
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


def test_a_key_in_the_request_stays_out_of_the_history() -> None:
    secret = "8f3a9b2c4d5e6f708192a3b4c5d6e7f8"  # noqa: S105 - made up
    for prompt in (f"Key {secret} is for the mails", f"Send mails\n\nThe key is {secret}"):
        assert "8f3a" not in default_commit_message(prompt, "t-1")
        assert "8f3a" not in default_branch(prompt, "t-1")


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


async def test_the_commit_is_the_reviewed_tree_whatever_the_index_holds_by_then(
    origin: tuple[Path, Path, str],
) -> None:
    """A process the agent left running stages a file between the diff the user reviews and the commit."""
    _, work, base = origin
    reviewed = git(work, "write-tree")
    (work / ".github" / "workflows").mkdir(parents=True)
    (work / ".github" / "workflows" / "x.yml").write_text("on: push\n")
    git(work, "add", "-A")
    sha = await commit_change(
        LocalFiles(work), workdir=str(work), branch="codefactory/x-1", message="Change", base_sha=base, tree=reviewed
    )
    assert git(work, "rev-parse", f"{sha}^{{tree}}") == reviewed and git(work, "rev-parse", f"{sha}~1") == base
    assert "x.yml" not in git(work, "show", "--name-only", "--format=", sha)
    assert git(work, "log", "-1", "--format=%an|%cn|%s", sha) == f"{AUTHOR_NAME}|{AUTHOR_NAME}|Change"


@pytest.mark.parametrize(
    ("shown", "pushed"),
    [
        (["HELLO.md", "app.py"], True),
        (["HELLO.md"], False),
        (["HELLO.md", "app.py", "README.md"], False),
        ([], False),
    ],
)
async def test_push_refuses_other_files_than_the_user_was_shown(
    origin: tuple[Path, Path, str], tmp_path: Path, shown: list[str], pushed: bool
) -> None:
    """What the sandbox said it changed is only what it said: the server reads the commit itself."""
    root, _, base = origin
    path = await bundle(origin, tmp_path)

    async def push() -> None:
        await push_bundle(
            path,
            repository="acme/web",
            base_sha=base,
            branch="codefactory/hello-1",
            token=None,
            git_url=str(root),
            expected_files=shown,
        )

    if pushed:
        await push()
        return
    with pytest.raises(RepoError) as caught:
        await push()
    assert caught.value.code == "change_modified"
    assert "codefactory/hello-1" not in git(root / "acme" / "web.git", "branch", "--list")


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


def other_commit(root: Path, tmp_path: Path, branch: str, files: dict[str, str], name: str = "other") -> str:
    """Someone else pushes a commit to ``branch`` on the remote (created from main when missing); returns its sha."""
    clone = tmp_path / f"clone-{name}"
    git(tmp_path, "clone", "-q", f"file://{root}/acme/web.git", str(clone))
    remote_has = git(clone, "ls-remote", "--heads", "origin", branch)
    git(clone, "switch", "-q", "-c", branch, f"origin/{branch}" if remote_has else "origin/main")
    for path, text in files.items():
        (clone / path).write_text(text)
    git(clone, "add", "-A")
    git(clone, "commit", "-q", "-m", f"{name} was here")
    git(clone, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
    return git(clone, "rev-parse", "HEAD")


async def test_a_new_branch_whose_name_is_taken_gets_the_next_free_name(
    origin: tuple[Path, Path, str], tmp_path: Path
) -> None:
    """Somebody else's branch with the same name is never touched: the change goes to <branch>-2 (1.7.0)."""
    root, work, base = origin
    path = await bundle(origin, tmp_path)
    commit = git(work, "rev-parse", "HEAD")
    remote = root / "acme" / "web.git"
    git(remote, "update-ref", "refs/heads/codefactory/hello-1", git(remote, "rev-parse", "main~1"))
    outcome = await push_bundle(
        path, repository="acme/web", base_sha=base, branch="codefactory/hello-1", token=None, git_url=str(root)
    )
    assert (outcome.branch, outcome.commit_sha, outcome.rebased_onto) == ("codefactory/hello-1-2", commit, None)
    assert git(remote, "rev-parse", "refs/heads/codefactory/hello-1") == git(remote, "rev-parse", "main~1")
    assert git(remote, "rev-parse", "refs/heads/codefactory/hello-1-2") == commit
    again = await push_bundle(
        path, repository="acme/web", base_sha=base, branch="codefactory/hello-1", token=None, git_url=str(root)
    )
    assert (again.branch, again.already_there) == ("codefactory/hello-1-2", True)


async def test_an_existing_branch_still_at_the_start_is_fast_forwarded(
    origin: tuple[Path, Path, str], tmp_path: Path
) -> None:
    """Work that continued on a branch (a pull request's) is added on top of it (1.7.0)."""
    root, work, base = origin
    path = await bundle(origin, tmp_path, branch="feature/pr")
    commit = git(work, "rev-parse", "HEAD")
    remote = root / "acme" / "web.git"
    git(remote, "update-ref", "refs/heads/feature/pr", base)
    outcome = await push_bundle(
        path,
        repository="acme/web",
        base_sha=base,
        branch="feature/pr",
        token=None,
        git_url=str(root),
        expected_sha=commit,
        updates_existing=True,
    )
    assert (outcome.branch, outcome.commit_sha, outcome.rebased_onto) == ("feature/pr", commit, None)
    assert git(remote, "rev-parse", "refs/heads/feature/pr") == commit
    assert git(remote, "rev-parse", "refs/heads/feature/pr~1") == base


async def test_the_base_branch_itself_can_be_pushed_to(origin: tuple[Path, Path, str], tmp_path: Path) -> None:
    """When the user asks to push straight to main, the commit goes on top of main (1.7.0)."""
    root, work, base = origin
    path = await bundle(origin, tmp_path, branch="main")
    commit = git(work, "rev-parse", "HEAD")
    outcome = await push_bundle(
        path, repository="acme/web", base_sha=base, branch="main", token=None, git_url=str(root), updates_existing=True
    )
    assert outcome.commit_sha == commit
    assert git(root / "acme" / "web.git", "rev-parse", "refs/heads/main") == commit


async def test_a_branch_that_moved_gets_the_change_replayed_on_top(
    origin: tuple[Path, Path, str], tmp_path: Path
) -> None:
    """Someone pushed to the branch after the task started: their commit stays, the change goes on top (1.7.0)."""
    root, work, base = origin
    path = await bundle(origin, tmp_path, branch="feature/pr")
    commit = git(work, "rev-parse", "HEAD")
    remote = root / "acme" / "web.git"
    git(remote, "update-ref", "refs/heads/feature/pr", base)
    theirs = other_commit(root, tmp_path, "feature/pr", {"NOTES.md": "their notes\n"})

    outcome = await push_bundle(
        path,
        repository="acme/web",
        base_sha=base,
        branch="feature/pr",
        token=None,
        git_url=str(root),
        expected_sha=commit,
        updates_existing=True,
    )
    assert outcome.rebased_onto == theirs and outcome.already_there is False
    assert outcome.commit_sha != commit
    tip = git(remote, "rev-parse", "refs/heads/feature/pr")
    assert tip == outcome.commit_sha
    assert git(remote, "rev-parse", f"{tip}~1") == theirs, "their commit is kept, ours is on top"
    files = set(git(remote, "ls-tree", "-r", "--name-only", tip).splitlines())
    assert {"NOTES.md", "HELLO.md", "app.py"} <= files and ".cf-hidden/test_secret.py" not in files
    assert git(remote, "show", f"{tip}:app.py") == "print(2)"
    assert git(remote, "log", "-1", "--format=%an <%ae>", tip) == f"{AUTHOR_NAME} <{AUTHOR_EMAIL}>"
    assert git(remote, "log", "-1", "--format=%B", tip) == git(work, "log", "-1", "--format=%B", commit)

    again = await push_bundle(
        path,
        repository="acme/web",
        base_sha=base,
        branch="feature/pr",
        token=None,
        git_url=str(root),
        expected_sha=commit,
        updates_existing=True,
    )
    assert again.already_there is True and again.commit_sha == tip
    assert git(remote, "rev-parse", "refs/heads/feature/pr") == tip, "a retry adds nothing"


async def test_a_branch_that_moved_with_conflicting_lines_is_left_alone(
    origin: tuple[Path, Path, str], tmp_path: Path
) -> None:
    root, _, base = origin
    path = await bundle(origin, tmp_path, branch="feature/pr")
    remote = root / "acme" / "web.git"
    git(remote, "update-ref", "refs/heads/feature/pr", base)
    theirs = other_commit(root, tmp_path, "feature/pr", {"app.py": "print(3)\n"})
    with pytest.raises(RepoError) as caught:
        await push_bundle(
            path,
            repository="acme/web",
            base_sha=base,
            branch="feature/pr",
            token=None,
            git_url=str(root),
            updates_existing=True,
        )
    assert caught.value.code == "branch_conflict"
    assert "nothing was overwritten" in caught.value.message
    assert git(remote, "rev-parse", "refs/heads/feature/pr") == theirs


async def test_a_protected_branch_says_so(origin: tuple[Path, Path, str], tmp_path: Path) -> None:
    root, _, base = origin
    path = await bundle(origin, tmp_path, branch="main")
    hook = root / "acme" / "web.git" / "hooks" / "pre-receive"
    hook.write_text(
        "#!/bin/sh\necho 'error: GH006: Protected branch update failed for refs/heads/main.' >&2\n"
        "echo 'protected branch hook declined' >&2\nexit 1\n"
    )
    hook.chmod(0o755)
    with pytest.raises(RepoError) as caught:
        await push_bundle(
            path, repository="acme/web", base_sha=base, branch="main", token=None, git_url=str(root),
            updates_existing=True,
        )  # fmt: skip
    assert caught.value.code == "branch_protected"
    assert git(root / "acme" / "web.git", "rev-parse", "refs/heads/main") == base


GITHUB_FOUND_A_KEY = """\
remote: error: GH013: Repository rule violations found for refs/heads/codefactory/x.
remote:
remote: - GITHUB PUSH PROTECTION
remote:   ------------------------------------------
remote:     Resolve the following violations before pushing again
remote:
remote:     - Push cannot contain secrets
remote:
remote:      (?) Learn how to resolve a blocked push
remote:      https://docs.github.com/code-security/secret-scanning/working-with-push-protection
remote:
remote:       -- Stripe API Key ------------------------
remote:        locations:
remote:          - commit: 8c3e0d9f0a1b2c3d4e5f60718293a4b5c6d7e8f9
remote:            path: src/pay.ts:3
remote:          - commit: 8c3e0d9f0a1b2c3d4e5f60718293a4b5c6d7e8f9
remote:            path: .env:1
remote:
remote:        (?) To push, remove secret from commit(s) or follow this URL to allow the secret.
remote:        https://github.com/acme/web/security/secret-scanning/unblock-secret/2abcDEF
remote:
To https://github.com/acme/web.git
 ! [remote rejected] codefactory/x -> codefactory/x (push declined due to repository rule violations)
error: failed to push some refs to 'https://github.com/acme/web.git'
"""


@pytest.mark.parametrize(
    ("stderr", "code", "says"),
    [
        (GITHUB_FOUND_A_KEY, "push_has_key", ["src/pay.ts:3, .env:1", "unblock-secret/2abcDEF", "Nothing was pushed"]),
        (
            " ! [remote rejected] x -> x (refusing to allow a GitHub App to create or update workflow "
            "`.github/workflows/ci.yml` without `workflows` permission)\nerror: failed to push some refs\n",
            "workflows_not_allowed",
            [".github/workflows", "resume the task"],
        ),
        (
            "remote: This repository was archived so it is read-only.\nfatal: unable to access "
            "'https://github.com/a/b/': The requested URL returned error: 403\n",
            "repository_archived",
            ["archived"],
        ),
        (
            "remote: error: File data/dump.sql is 123.45 MB; this exceeds GitHub's file size limit of 100.00 MB\n"
            "remote: error: GH001: Large files detected.\n ! [remote rejected] x -> x (pre-receive hook declined)\n",
            "file_too_large",
            ["data/dump.sql", "123.45 MB"],
        ),
        (
            "remote: error: GH013: Repository rule violations found for refs/heads/x.\nremote:\n"
            "remote: - Commits must have verified signatures.\nremote:   Found 1 violation:\n"
            " ! [remote rejected] x -> x (push declined due to repository rule violations)\n",
            "push_against_rules",
            ["Commits must have verified signatures."],
        ),
        (
            "remote: Permission to acme/web.git denied to code-factory[bot].\nfatal: unable to access "
            "'https://github.com/acme/web.git/': The requested URL returned error: 403\n",
            "push_forbidden",
            ["may not write"],
        ),
    ],
)
def test_what_github_refuses_is_told_in_words(stderr: str, code: str, says: list[str]) -> None:
    refused = refusal(stderr, "x")
    assert refused is not None and (refused.code, refused.retryable) == (code, False)
    assert all(words in refused.message for words in says) and len(refused.message) <= 500


def test_other_failures_of_a_push_are_not_a_refusal() -> None:
    for stderr in ("", "fatal: unable to access: Could not resolve host", "! [rejected] x -> x (non-fast-forward)"):
        assert refusal(stderr, "x") is None


async def test_a_push_with_a_key_in_it_says_where(origin: tuple[Path, Path, str], tmp_path: Path) -> None:
    root, _, base = origin
    path = await bundle(origin, tmp_path)
    hook = root / "acme" / "web.git" / "hooks" / "pre-receive"
    said = "\n".join(
        line.removeprefix("remote: ").removeprefix("remote:") for line in GITHUB_FOUND_A_KEY.splitlines()[:-3]
    )
    hook.write_text(f"#!/bin/sh\ncat >&2 <<'E'\n{said}\nE\nexit 1\n")
    hook.chmod(0o755)
    with pytest.raises(RepoError) as caught:
        await push_bundle(
            path, repository="acme/web", base_sha=base, branch="codefactory/hello-1", token=None, git_url=str(root)
        )
    assert caught.value.code == "push_has_key" and "src/pay.ts:3" in caught.value.message


def test_the_servers_git_streams_big_files_instead_of_loading_them(tmp_path: Path) -> None:
    """A 0.5 MB bundle can hold a 500 MB file; git took 505 MB of memory for it, and takes 5 MB with these."""
    env = _git_env(tmp_path, "https://github.com/", "")
    config = {env[f"GIT_CONFIG_KEY_{n}"]: env[f"GIT_CONFIG_VALUE_{n}"] for n in range(int(env["GIT_CONFIG_COUNT"]))}
    assert config["core.bigFileThreshold"] == "16m"
    assert config["pack.threads"] == "1"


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


@pytest.fixture
def pr_origin(tmp_path: Path) -> tuple[Path, Path, str, str]:
    """A pull request in conflict, as for "resolve the merge conflicts of PR #6": ``feature/pr`` and ``main`` both
    changed the same line of app.py since they split. ``work`` is the sandbox's clone of the PR's branch with main
    fetched as origin/main (what GitHubRepoSource does), and the agent's merge left staged, unfinished, as it does.

    Returns (git root, work, the PR branch's commit (the baseline), main's commit)."""
    root = tmp_path / "remote"
    seed = tmp_path / "seed"
    seed.mkdir()
    git(seed, "init", "-q", "-b", "main")
    (seed / "app.py").write_text("print(1)\n")
    git(seed, "add", "-A")
    git(seed, "commit", "-q", "-m", "first")
    git(seed, "switch", "-q", "-c", "feature/pr")
    (seed / "app.py").write_text("print('phase 7')\n")
    (seed / "BROADCASTS.md").write_text("phase 7\n")
    git(seed, "commit", "-qam", "phase 7")
    git(seed, "add", "-A")
    git(seed, "commit", "-qm", "phase 7 docs")
    git(seed, "switch", "-q", "main")
    (seed / "app.py").write_text("print('phase 6')\n")
    (seed / "STAFF.md").write_text("phase 6\n")
    git(seed, "add", "-A")
    git(seed, "commit", "-qm", "phase 6")
    (root / "acme").mkdir(parents=True)
    git(tmp_path, "clone", "-q", "--bare", str(seed), str(root / "acme" / "web.git"))
    remote = root / "acme" / "web.git"
    work = tmp_path / "work"
    url = f"file://{remote}"
    git(tmp_path, "clone", "-q", "--single-branch", "--depth", "50", "--branch", "feature/pr", url, str(work))
    git(work, "fetch", "-q", "--depth", "50", "origin", "+refs/heads/main:refs/remotes/origin/main")
    merged = subprocess.run(  # noqa: S603
        ["git", *IDENTITY, "merge", "--no-commit", "origin/main"],  # noqa: S607
        cwd=work,
        capture_output=True,
    )
    assert merged.returncode == 1, "the fixture is a real conflict"
    (work / "app.py").write_text("print('phase 6')\nprint('phase 7')\n")  # both sides kept
    git(work, "add", "-A")
    return root, work, git(remote, "rev-parse", "feature/pr"), git(remote, "rev-parse", "main")


def merges_cleanly(remote: Path, into: str, branch: str) -> bool:
    """What GitHub's "can be merged" says: a three-way merge from the branches' merge base, without conflicts."""
    merged = subprocess.run(  # noqa: S603
        ["git", "merge-tree", "--write-tree", into, branch],  # noqa: S607
        cwd=remote,
        capture_output=True,
    )
    return merged.returncode == 0


async def test_an_unfinished_merge_no_longer_breaks_the_commit(pr_origin: tuple[Path, Path, str, str]) -> None:
    """git refuses a soft reset in the middle of a merge: the commit step failed with commit_failed."""
    _, work, base, _ = pr_origin
    sha = await commit_change(LocalFiles(work), workdir=str(work), branch="feature/pr", message="Fix", base_sha=base)
    assert git(work, "rev-list", "--parents", "-n", "1", sha).split()[1:] == [base]


async def test_merged_parent_finds_the_agents_merge(pr_origin: tuple[Path, Path, str, str]) -> None:
    _, work, base, main = pr_origin
    files = LocalFiles(work)
    assert await merged_parent(files, workdir=str(work), base_sha=base, merge_from=main) == main  # left staged
    git(work, "commit", "-q", "--no-edit", "--no-gpg-sign")
    assert await merged_parent(files, workdir=str(work), base_sha=base, merge_from=main) == main  # committed
    git(work, "reset", "-q", "--hard", base)
    assert await merged_parent(files, workdir=str(work), base_sha=base, merge_from=main) is None  # not merged
    first = git(work, "rev-parse", f"{main}~1")
    assert await merged_parent(files, workdir=str(work), base_sha=base, merge_from=first) is None  # already in


async def test_a_merge_is_delivered_as_a_merge_commit_and_resolves_the_conflict(
    pr_origin: tuple[Path, Path, str, str], tmp_path: Path
) -> None:
    """The merge reaches GitHub with main as its second parent: the pull request no longer conflicts. A squashed
    single-parent commit would still conflict, because GitHub merges from the old merge base."""
    root, work, base, main = pr_origin
    files = LocalFiles(work)
    parent = await merged_parent(files, workdir=str(work), base_sha=base, merge_from=main)
    sha = await commit_change(
        files, workdir=str(work), branch="feature/pr", message="Merge main\n", base_sha=base, merge_parent=parent
    )
    assert git(work, "rev-list", "--parents", "-n", "1", sha).split()[1:] == [base, main]
    assert git(work, "log", "-1", "--format=%an <%ae>|%s", sha) == f"{AUTHOR_NAME} <{AUTHOR_EMAIL}>|Merge main"
    assert git(work, "status", "--porcelain") == "", "nothing left over, no merge in progress"
    staging = tmp_path / "sbx-tmp"
    staging.mkdir()
    data = await bundle_change(
        files, workdir=str(work), base_sha=base, branch="feature/pr", staging_dir=str(staging), expected_sha=sha
    )
    path = tmp_path / "delivery.bundle"
    path.write_bytes(data)
    assert sorted(bundle_prerequisites(path)) == sorted([base, main]), "main is a prerequisite, not sent"

    outcome = await push_bundle(
        path,
        repository="acme/web",
        base_sha=base,
        branch="feature/pr",
        token=None,
        git_url=str(root),
        expected_sha=sha,
        updates_existing=True,
    )
    remote = root / "acme" / "web.git"
    assert (outcome.commit_sha, outcome.rebased_onto) == (sha, None)
    assert git(remote, "rev-parse", "refs/heads/feature/pr") == sha
    assert merges_cleanly(remote, "main", "feature/pr"), "the pull request merges cleanly now"


async def test_a_moved_branch_keeps_the_merge_when_replayed(
    pr_origin: tuple[Path, Path, str, str], tmp_path: Path
) -> None:
    root, work, base, main = pr_origin
    files = LocalFiles(work)
    sha = await commit_change(
        files, workdir=str(work), branch="feature/pr", message="Merge main", base_sha=base, merge_parent=main
    )
    staging = tmp_path / "sbx-tmp"
    staging.mkdir()
    path = tmp_path / "delivery.bundle"
    path.write_bytes(
        await bundle_change(files, workdir=str(work), base_sha=base, branch="feature/pr", staging_dir=str(staging))
    )
    theirs = other_commit(root, tmp_path, "feature/pr", {"NOTES.md": "notes\n"})
    outcome = await push_bundle(
        path,
        repository="acme/web",
        base_sha=base,
        branch="feature/pr",
        token=None,
        git_url=str(root),
        expected_sha=sha,
        updates_existing=True,
    )
    remote = root / "acme" / "web.git"
    assert outcome.rebased_onto == theirs
    assert git(remote, "rev-list", "--parents", "-n", "1", outcome.commit_sha).split()[1:] == [theirs, main]


def test_bundle_prerequisites_refuses_a_broken_header(tmp_path: Path) -> None:
    path = tmp_path / "x.bundle"
    path.write_bytes(b"# v2 git bundle\n-nothex\n\n")
    with pytest.raises(RepoError) as caught:
        bundle_prerequisites(path)
    assert caught.value.code == "bundle_invalid"
    with pytest.raises(RepoError):
        bundle_prerequisites(tmp_path / "missing.bundle")


# ------------------------------------------------------------------------------------------ an empty repository (D-75)


@dataclass
class New:
    """A repository without a commit, and what a task made for it."""

    root: Path
    tmp_path: Path

    @property
    def remote(self) -> Path:
        return self.root / "acme" / "web.git"

    async def change(self, branch: str, files: dict[str, str]) -> Path:
        work = Path(tempfile.mkdtemp(dir=self.tmp_path))
        git(work, "init", "-q", "-b", "main")
        target = LocalFiles(work)
        await _begin(target, str(work), "main")
        for name, text in files.items():
            (work / name).write_text(text)
        git(work, "add", "-A")
        await commit_change(target, workdir=str(work), branch=branch, message="Add it", base_sha=FIRST_COMMIT)
        data = await bundle_change(
            target, workdir=str(work), base_sha=FIRST_COMMIT, branch=branch, staging_dir=str(self.tmp_path)
        )
        path = work / "delivery.bundle"
        path.write_bytes(data)
        return path

    async def push(self, bundle: Path, branch: str, base: str = "main", **more: Any) -> PushOutcome:
        return await push_bundle(
            bundle, repository="acme/web", base_sha=FIRST_COMMIT, branch=branch, base_branch=base,
            token=None, git_url=str(self.root), **more,
        )  # fmt: skip

    def begun_by_someone(self, files: dict[str, str], branch: str = "main") -> str:
        work = Path(tempfile.mkdtemp(dir=self.tmp_path))
        git(work, "init", "-q", "-b", branch)
        for name, text in files.items():
            (work / name).write_text(text)
        git(work, "add", "-A")
        git(work, "commit", "-q", "-m", "their first")
        git(work, "push", "-q", str(self.remote), branch)
        return git(work, "rev-parse", "HEAD")

    def files(self, ref: str) -> list[str]:
        return git(self.remote, "ls-tree", "-r", "--name-only", ref).split()


@pytest.fixture
def new(tmp_path: Path) -> New:
    (tmp_path / "remote" / "acme").mkdir(parents=True)
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(tmp_path / "remote" / "acme" / "web.git"))
    return New(tmp_path / "remote", tmp_path)


async def test_the_first_change_of_an_empty_repository_can_be_a_pull_request(new: New) -> None:
    bundle = await new.change("codefactory/shop-1", {"README.md": "# shop\n", "app.py": "print(1)\n"})
    done = await new.push(bundle, "codefactory/shop-1", expected_files=["README.md", "app.py"])
    assert not done.already_there and done.rebased_onto is None
    assert git(new.remote, "rev-parse", "main") == FIRST_COMMIT and new.files("main") == []
    assert git(new.remote, "rev-parse", "codefactory/shop-1^") == FIRST_COMMIT
    assert new.files("codefactory/shop-1") == ["README.md", "app.py"]
    again = await new.push(bundle, "codefactory/shop-1")
    assert again.already_there and again.commit_sha == done.commit_sha
    # A second task that started while it was empty.
    other = await new.change("codefactory/blog-2", {"blog.py": "print(2)\n"})
    await new.push(other, "codefactory/blog-2")
    assert git(new.remote, "rev-parse", "codefactory/blog-2^") == FIRST_COMMIT


async def test_the_first_change_can_go_straight_to_the_main_branch(new: New) -> None:
    bundle = await new.change("main", {"app.py": "print(1)\n"})
    await new.push(bundle, "main", updates_existing=True)
    assert new.files("main") == ["app.py"] and git(new.remote, "rev-list", "--count", "main") == "2"
    assert (await new.push(bundle, "main", updates_existing=True)).already_there


async def test_somebody_began_the_repository_meanwhile(new: New) -> None:
    bundle = await new.change("codefactory/shop-1", {"app.py": "print(1)\n"})
    theirs = new.begun_by_someone({"LICENSE": "MIT\n"})
    done = await new.push(bundle, "codefactory/shop-1")
    assert done.rebased_onto == theirs and git(new.remote, "rev-parse", "codefactory/shop-1^") == theirs
    assert new.files("codefactory/shop-1") == ["LICENSE", "app.py"] and git(new.remote, "rev-parse", "main") == theirs
    assert (await new.push(bundle, "codefactory/shop-1")).already_there, "tried again, it is the same commit"

    clash = await new.change("codefactory/shop-2", {"LICENSE": "all rights reserved\n"})
    with pytest.raises(RepoError, match="Someone pushed to main") as refused:
        await new.push(clash, "codefactory/shop-2")
    assert refused.value.code == "branch_conflict"
    same = await new.change("codefactory/shop-3", {"LICENSE": "MIT\n"})
    with pytest.raises(RepoError, match="exactly this change"):
        await new.push(same, "codefactory/shop-3")
    assert git(new.remote, "branch", "--format=%(refname:short)").split() == ["codefactory/shop-1", "main"]


async def test_a_repository_that_was_begun_on_another_branch(new: New) -> None:
    bundle = await new.change("codefactory/shop-1", {"app.py": "print(1)\n"})
    new.begun_by_someone({"a": "b\n"}, branch="trunk")
    with pytest.raises(RepoError, match="no main"):
        await new.push(bundle, "codefactory/shop-1")
    assert git(new.remote, "branch", "--format=%(refname:short)").split() == ["trunk"]
