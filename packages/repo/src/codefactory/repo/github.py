"""``GitHubRepoSource``: clone a GitHub repository inside the sandbox (brief 02 §3 WS-G.2, D-16).

The clone token reaches the sandbox only as a 0600 file in a 0700 directory, read by a ``GIT_ASKPASS`` script. Both
are deleted right after the clone, whether it worked or not, and before the agent starts. The remote URL never holds
credentials, and the token never appears in a command line (only the paths of the files do).

The baseline is the cloned ``HEAD``: no extra commit, ``had_git=True``.

With ``work_branch`` (contracts 1.7.0) the clone starts from that branch when it exists on GitHub (work continues on
a pull request's branch, as a developer would); otherwise from ``base_branch``. The baseline's ``branch`` says which.
"""

from __future__ import annotations

import uuid

from codefactory.contracts import GitHubRepoSource as GitHubRepoSourceSpec
from codefactory.contracts import LocalRepoSource as LocalRepoSourceSpec
from codefactory.contracts import RepoSourceSpec
from codefactory.core import RepoError, get_logger
from codefactory.repo.base import GitTokenProvider, RepoBaseline, RepoSource, SandboxFiles
from codefactory.repo.gitutil import GIT, check_branch, check_sha, failure, ok, q, remote_url
from codefactory.repo.local import LocalRepoSource

log = get_logger(__name__)

CLONE_DEPTH = 50
CLONE_TIMEOUT_S = 600
SECRET_ROOT = "/tmp"  # noqa: S105, S108 - a directory inside the sandbox, not a secret
GIT_USERNAME = "x-access-token"  # what GitHub expects as the user name for an installation token


def askpass_script(token_path: str) -> bytes:
    """A ``GIT_ASKPASS`` helper: git asks for the user name, then the password (the token, read from a file)."""
    return (
        f"#!/bin/sh\ncase \"$1\" in\n  Username*) printf '%s\\n' {GIT_USERNAME} ;;\n  *) cat {q(token_path)} ;;\nesac\n"
    ).encode()


class GitHubRepoSource:
    """A GitHub repository, cloned in the sandbox with a pull token from a ``GitTokenProvider``."""

    def __init__(
        self,
        spec: GitHubRepoSourceSpec,
        *,
        tokens: GitTokenProvider,
        git_url: str = "https://github.com",
        depth: int = CLONE_DEPTH,
        secret_root: str = SECRET_ROOT,
    ) -> None:
        self.spec = spec
        self._tokens = tokens
        self._remote = remote_url(git_url, spec.repository)
        self._depth = depth
        self._secret_root = secret_root.rstrip("/")
        if spec.base_branch is not None:
            check_branch(spec.base_branch)
        if spec.work_branch is not None:
            check_branch(spec.work_branch)

    @property
    def remote(self) -> str:
        """The URL cloned from (never holds credentials)."""
        return self._remote

    async def materialize(self, target: SandboxFiles, *, workdir: str) -> RepoBaseline:
        spec = self.spec
        grant = await self._tokens.repo_token(
            user_id=spec.user_id, connection_id=spec.connection_id, repository=spec.repository, access="pull"
        )
        token = grant.token.get_secret_value()
        secret_dir = f"{self._secret_root}/cf-git-{uuid.uuid4().hex}"
        token_path, askpass_path = f"{secret_dir}/token", f"{secret_dir}/askpass"
        try:
            made = await target.execute(f"umask 077 && mkdir -m 700 {q(secret_dir)}", cwd="/", timeout_s=30)
            if not ok(made):
                raise failure(made, "clone_failed", "Could not prepare the clone in the sandbox.")
            await target.upload(token.encode(), token_path)
            await target.upload(askpass_script(token_path), askpass_path)
            chmod = await target.execute(
                f"chmod 600 {q(token_path)} && chmod 700 {q(askpass_path)}", cwd="/", timeout_s=30
            )
            if not ok(chmod):
                raise failure(chmod, "clone_failed", "Could not prepare the clone in the sandbox.")
            auth = f"GIT_ASKPASS={q(askpass_path)} GIT_TERMINAL_PROMPT=0 GCM_INTERACTIVE=never "
            wanted = spec.base_branch
            work = spec.work_branch
            if work and work != spec.base_branch and await self._branch_exists(target, auth, work, token):
                wanted = work
            branch = f"--branch {q(wanted)} " if wanted else ""
            cloned = await target.execute(
                f"{auth}{GIT} clone --quiet --no-tags --single-branch --depth {self._depth} {branch}"
                f"-- {q(self._remote)} {q(workdir)}",
                cwd="/",
                timeout_s=CLONE_TIMEOUT_S,
            )
            if not ok(cloned):
                raise failure(cloned, "clone_failed", f"Could not clone {spec.repository}.", token)
        finally:
            await _remove_secrets(target, secret_dir)

        head = await target.execute(f"{GIT} rev-parse HEAD && {GIT} symbolic-ref --short HEAD", cwd=workdir)
        lines = head.stdout.split()
        if not ok(head) or len(lines) != 2:
            raise failure(head, "baseline_failed", "Could not read the cloned commit.")
        sha, base_branch = check_sha(lines[0]), lines[1]
        if wanted and base_branch != wanted:
            raise RepoError("baseline_failed", "The clone is not on the requested branch.")
        check_branch(base_branch)
        log.info("repo_cloned", repository=spec.repository, branch=base_branch, sha=sha)
        return RepoBaseline(workdir=workdir, baseline_sha=sha, had_git=True, branch=base_branch)

    async def _branch_exists(self, target: SandboxFiles, auth: str, branch: str, token: str) -> bool:
        """Whether ``branch`` is on GitHub (``git ls-remote``, exit 2 means "no such ref")."""
        listed = await target.execute(
            f"{auth}{GIT} ls-remote --exit-code --heads -- {q(self._remote)} {q('refs/heads/' + branch)}",
            cwd="/",
            timeout_s=120,
        )
        if ok(listed):
            return True
        if listed.exit_code == 2:
            return False
        raise failure(listed, "clone_failed", f"Could not list the branches of {self.spec.repository}.", token)


async def _remove_secrets(target: SandboxFiles, secret_dir: str) -> None:
    """Delete the token and helper. If that fails the run must stop (the agent must never start next to a token),
    so this raises, replacing any clone error."""
    try:
        removed = await target.execute(f"rm -rf {q(secret_dir)}", cwd="/", timeout_s=30)
        removed_ok = ok(removed)
    except Exception as error:
        log.error("clone_secret_cleanup_failed", error=type(error).__name__)
        removed_ok = False
    if not removed_ok:
        log.error("clone_secret_cleanup_failed")
        raise RepoError("clone_secret_cleanup_failed", "Could not remove the clone credentials from the sandbox.")


class RepoSources:
    """The runner's ``RepoSourceFactory`` when GitHub is configured: local paths as ``repo_source_for`` does, GitHub
    repositories through ``tokens`` (normally a ``SuperfillBroker``)."""

    def __init__(self, tokens: GitTokenProvider, *, git_url: str = "https://github.com") -> None:
        self.tokens = tokens
        self.git_url = git_url

    def __call__(self, spec: RepoSourceSpec) -> RepoSource:
        match spec:
            case LocalRepoSourceSpec():
                return LocalRepoSource.from_spec(spec)
            case GitHubRepoSourceSpec():
                return GitHubRepoSource(spec, tokens=self.tokens, git_url=self.git_url)
