"""``GitHubRepoSource``: clone a GitHub repository inside the sandbox (brief 02 §3 WS-G.2, D-16).

The clone token reaches the sandbox only as a 0600 file in a 0700 directory, read by a ``GIT_ASKPASS`` script. Both
are deleted right after the clone, whether it worked or not, and before the agent starts. The remote URL never holds
credentials, and the token never appears in a command line (only the paths of the files do).

The baseline is the cloned ``HEAD``: no extra commit, ``had_git=True``. A repository without any commit gets a first one
without files, always the same (D-75).

With ``work_branch`` (contracts 1.7.0) the clone starts from that branch when it exists on GitHub (work continues on
a pull request's branch, as a developer would); otherwise from ``base_branch``. The baseline's ``branch`` says which.
Continuing on a work branch, the base branch (the default branch when none is named) is fetched too, as
``origin/<base>``, with history back to the two branches' merge base: the agent can merge it (resolve a pull request's
conflicts) although it has no access to GitHub. The baseline's ``base_tip`` is that commit.
"""

from __future__ import annotations

import uuid

from codefactory.contracts import GitHubRepoSource as GitHubRepoSourceSpec
from codefactory.contracts import LocalRepoSource as LocalRepoSourceSpec
from codefactory.contracts import RepoSourceSpec
from codefactory.core import RepoError, get_logger
from codefactory.repo.base import CommandOutcome, GitTokenProvider, RepoBaseline, RepoSource, SandboxFiles
from codefactory.repo.gitutil import (
    FIRST_COMMIT,
    FIRST_COMMIT_ARGS,
    FIRST_COMMIT_ENV,
    GIT,
    check_branch,
    check_sha,
    failure,
    ok,
    q,
    remote_url,
)
from codefactory.repo.local import LocalRepoSource

log = get_logger(__name__)

CLONE_DEPTH = 50
BASE_DEEPEN = 500  # commits more, per side, when the work branch and its base share no commit in the shallow clone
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
            # No personal git configuration while the token is in play: a rule there (url.<x>.insteadOf) can send the
            # clone, token included, to another server.
            auth = (
                f"GIT_CONFIG_GLOBAL=/dev/null GIT_ASKPASS={q(askpass_path)} GIT_TERMINAL_PROMPT=0 "
                "GCM_INTERACTIVE=never "
            )
            wanted = spec.base_branch
            work = spec.work_branch
            if work and work != spec.base_branch and await self._branch_exists(target, auth, work, token):
                wanted = work
            cloned = await self._clone(target, auth, workdir, wanted)
            empty = await self._is_empty(target, auth, workdir, cloned=ok(cloned))
            if empty and not ok(cloned):  # there is no branch of that name, nor any other
                cloned = await self._clone(target, auth, workdir, None)
            if not ok(cloned):
                raise failure(cloned, "clone_failed", f"Could not clone {spec.repository}.", token)
            base_tip: str | None = None
            base_name = spec.base_branch
            if work is not None and wanted == work:
                # Work continues on another branch (a pull request's): its base comes too, while the token is still
                # here, so the agent can merge it (resolve the pull request's conflicts) with no access of its own.
                base_name = base_name or await self._default_branch(target, auth)
                if base_name is not None and base_name != work:
                    base_tip = await self._fetch_base(target, auth, workdir, base_name, work)
        finally:
            await _remove_secrets(target, secret_dir)

        if empty:
            await _begin(target, workdir, spec.base_branch)
        head = await target.execute(f"{GIT} rev-parse HEAD && {GIT} symbolic-ref --short HEAD", cwd=workdir)
        lines = head.stdout.split()
        if not ok(head) or len(lines) != 2:
            raise failure(head, "baseline_failed", "Could not read the cloned commit.")
        sha, base_branch = check_sha(lines[0]), lines[1]
        if wanted and base_branch != wanted:
            raise RepoError("baseline_failed", "The clone is not on the requested branch.")
        check_branch(base_branch)
        log.info("repo_cloned", repository=spec.repository, branch=base_branch, sha=sha, base_tip=base_tip, empty=empty)
        return RepoBaseline(
            workdir=workdir,
            baseline_sha=sha,
            had_git=True,
            branch=base_branch,
            base_branch=base_name if base_tip is not None else None,
            base_tip=base_tip,
            empty=empty,
        )

    async def _clone(self, target: SandboxFiles, auth: str, workdir: str, branch: str | None) -> CommandOutcome:
        named = f"--branch {q(branch)} " if branch else ""
        return await target.execute(
            f"{auth}{GIT} -c init.defaultBranch=main clone --quiet --no-tags --single-branch --depth {self._depth} "
            f"{named}-- {q(self._remote)} {q(workdir)}",
            cwd="/",
            timeout_s=CLONE_TIMEOUT_S,
        )

    async def _is_empty(self, target: SandboxFiles, auth: str, workdir: str, *, cloned: bool) -> bool:
        """Whether the repository has no commit at all, as one that was just made on GitHub (D-75)."""
        if cloned and ok(await target.execute(f"{GIT} rev-parse -q --verify HEAD", cwd=workdir, timeout_s=60)):
            return False
        listed = await target.execute(f"{auth}{GIT} ls-remote -- {q(self._remote)}", cwd="/", timeout_s=120)
        return ok(listed) and not listed.stdout.strip()

    async def _default_branch(self, target: SandboxFiles, auth: str) -> str | None:
        """The repository's default branch (``git ls-remote --symref``), or None when it cannot be told."""
        listed = await target.execute(
            f"{auth}{GIT} ls-remote --symref -- {q(self._remote)} HEAD", cwd="/", timeout_s=120
        )
        if not ok(listed):
            return None
        for line in listed.stdout.splitlines():
            ref, _, name = line.partition("\t")
            if ref.startswith("ref: refs/heads/") and name.strip() == "HEAD":
                branch = ref.removeprefix("ref: refs/heads/").strip()
                try:
                    return check_branch(branch)
                except RepoError:
                    return None
        return None

    async def _fetch_base(self, target: SandboxFiles, auth: str, workdir: str, base: str, work: str) -> str | None:
        """Fetch ``base`` as ``origin/<base>`` with enough history to merge it into the work branch (their merge base
        must be in the shallow clone: deepened, then the whole history, until it is). Returns the base's commit, or
        None when the base cannot be fetched (deleted, say): the task still runs, only without it."""
        refspecs = " ".join(q(f"+refs/heads/{b}:refs/remotes/origin/{b}") for b in (base, work))
        tip_ref = q(f"refs/remotes/origin/{base}")
        fetched = await target.execute(
            f"{auth}{GIT} fetch --quiet --no-tags --depth {self._depth} origin {refspecs}",
            cwd=workdir,
            timeout_s=CLONE_TIMEOUT_S,
        )
        if not ok(fetched):
            log.warning("base_branch_not_fetched", branch=base, exit_code=fetched.exit_code)
            return None
        for deeper in (f"--deepen={BASE_DEEPEN}", "--unshallow"):
            related = await target.execute(f"{GIT} merge-base HEAD {tip_ref}", cwd=workdir, timeout_s=60)
            if ok(related):
                break
            deepened = await target.execute(
                f"{auth}{GIT} fetch --quiet --no-tags {deeper} origin {refspecs}",
                cwd=workdir,
                timeout_s=CLONE_TIMEOUT_S,
            )
            if not ok(deepened):
                log.warning("base_history_not_fetched", branch=base, exit_code=deepened.exit_code)
                break
        tip = await target.execute(
            f"{GIT} rev-parse --verify {q(f'refs/remotes/origin/{base}^{{commit}}')}", cwd=workdir
        )
        if not ok(tip):
            return None
        return check_sha(tip.stdout.strip())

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


async def _begin(target: SandboxFiles, workdir: str, branch: str | None) -> None:
    """Give an empty repository a first commit, on the branch the user named or the one GitHub has for it."""
    who = " ".join(f"{name}={q(value)}" for name, value in FIRST_COMMIT_ENV.items())
    named = f"{GIT} symbolic-ref HEAD {q('refs/heads/' + branch)} && " if branch else ""
    begun = await target.execute(
        f"{named}{GIT} mktree </dev/null >/dev/null && "
        f"cf_first=$({who} {GIT} {' '.join(map(q, FIRST_COMMIT_ARGS))}) && "
        f'test "$cf_first" = {FIRST_COMMIT} && {GIT} update-ref HEAD "$cf_first"',
        cwd=workdir,
        timeout_s=60,
    )
    if not ok(begun):
        raise failure(begun, "baseline_failed", "Could not begin the empty repository.")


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
