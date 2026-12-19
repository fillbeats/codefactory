"""Delivery: commit the agent's change in the sandbox, keep it as a git bundle, push it later from the host (D-15).

In the sandbox (``commit_change``, ``bundle_change``) git runs with the repository's hooks, signing and credential
helpers switched off. On the host (``push_bundle``) git only ever works in a temporary *bare* repository: nothing is
checked out, so no hook, filter or attribute from the repository runs here. The push token travels only in the
environment of the git processes (``GIT_CONFIG_*``), scoped to the remote's URL: never in argv, config files, the
remote URL, logs or error messages. Pushes never force.
"""

from __future__ import annotations

import asyncio
import base64
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path

from pydantic import SecretStr

from codefactory.contracts import HIDDEN_CHECKS_DIRNAME
from codefactory.core import RepoError, get_logger
from codefactory.repo.base import SandboxFiles
from codefactory.repo.gitutil import GIT, check_branch, check_repository, check_sha, failure, ok, q, remote_url, scrub

log = get_logger(__name__)

AUTHOR_NAME = "Code Factory"
AUTHOR_EMAIL = "codefactory@users.noreply.github.com"
BRANCH_PREFIX = "codefactory/"
SLUG_CHARS = 30
MAX_BUNDLE_BYTES = 100 * 1024 * 1024
STAGING_DIR = "/tmp"  # noqa: S108 - a path inside the sandbox, not on this machine
HOST_GIT_TIMEOUT_S = 300.0

_AUTHOR_ENV = (
    f"GIT_AUTHOR_NAME={q(AUTHOR_NAME)} GIT_AUTHOR_EMAIL={AUTHOR_EMAIL} "
    f"GIT_COMMITTER_NAME={q(AUTHOR_NAME)} GIT_COMMITTER_EMAIL={AUTHOR_EMAIL}"
)


# --------------------------------------------------------------------------------------------- names and messages


def default_branch(prompt: str, task_id: str) -> str:
    """``codefactory/<slug of the prompt, at most 30 chars>-<first 8 chars of the task id>``."""
    slug = re.sub(r"[^a-z0-9]+", "-", prompt.lower()).strip("-")[:SLUG_CHARS].strip("-") or "change"
    short = re.sub(r"[^a-z0-9]+", "", task_id.lower())[:8] or "task"
    return check_branch(f"{BRANCH_PREFIX}{slug}-{short}")


def default_commit_message(prompt: str, task_id: str) -> str:
    """First line of the prompt as the subject (at most 72 chars), the full prompt as the body, and the task id."""
    text = prompt.strip()
    first = text.splitlines()[0].strip() if text else "Code Factory change"
    subject = first if len(first) <= 72 else first[:71].rstrip() + "…"
    body = text if text != first else ""
    parts = [subject, body[:1500].rstrip(), f"Code Factory task: {task_id}"]
    return "\n\n".join(part for part in parts if part) + "\n"


# --------------------------------------------------------------------------------------------- in the sandbox


async def commit_change(
    target: SandboxFiles, *, workdir: str, branch: str, message: str, base_sha: str | None = None
) -> str:
    """Commit the already-staged index on a new ``branch`` and return the commit id.

    The index must hold the change (the runner's ``collect_diff`` ran ``git add -A``). With ``base_sha`` the branch
    starts from that commit whatever the agent did to ``HEAD`` (a soft reset keeps the index), so the result is
    exactly one commit on top of the base. ``.cf-hidden/`` is never committed. Fixed author, no hooks, no signing.
    """
    check_branch(branch)
    if not message.strip():
        raise RepoError("commit_failed", "The commit message is empty.")
    steps: list[str] = []
    if base_sha is not None:
        steps.append(f"{GIT} reset -q --soft {check_sha(base_sha)}")
    steps += [
        f"{GIT} switch -q -C {q(branch)}",
        # .cf-hidden/ as it is in the base (normally absent): hidden checks never enter the commit.
        f"{GIT} reset -q HEAD -- {q(HIDDEN_CHECKS_DIRNAME)}",
        f"{_AUTHOR_ENV} {GIT} commit -q --no-verify --no-edit --cleanup=verbatim -m {q(message)}",
        f"{GIT} rev-parse HEAD",
    ]
    committed = await target.execute(" && ".join(steps), cwd=workdir, timeout_s=120)
    if not ok(committed):
        raise failure(committed, "commit_failed", "Could not commit the change.")
    sha = committed.stdout.strip().splitlines()[-1] if committed.stdout.strip() else ""
    return check_sha(sha)


async def bundle_change(
    target: SandboxFiles,
    *,
    workdir: str,
    base_sha: str,
    branch: str,
    staging_dir: str = STAGING_DIR,
    max_bytes: int = MAX_BUNDLE_BYTES,
) -> bytes:
    """``git bundle create`` of ``base_sha..refs/heads/<branch>``, copied out of the sandbox, then deleted there."""
    check_sha(base_sha)
    check_branch(branch)
    path = f"{staging_dir.rstrip('/')}/cf-bundle-{uuid.uuid4().hex}.bundle"
    try:
        made = await target.execute(
            f"{GIT} bundle create -q {q(path)} {base_sha}..{q('refs/heads/' + branch)} && wc -c < {q(path)}",
            cwd=workdir,
            timeout_s=300,
        )
        if not ok(made):
            raise failure(made, "bundle_failed", "Could not bundle the change.")
        size = made.stdout.strip().splitlines()[-1].strip() if made.stdout.strip() else ""
        if not size.isdigit() or int(size) > max_bytes:
            raise RepoError("bundle_too_large", f"The change is larger than {max_bytes // (1024 * 1024)} MB.")
        data = await target.download(path)
    finally:
        try:
            await target.execute(f"rm -f {q(path)}", cwd="/", timeout_s=30)
        except Exception as error:
            log.warning("bundle_cleanup_failed", error=type(error).__name__)
    if not data.startswith(b"# v2 git bundle") and not data.startswith(b"# v3 git bundle"):
        raise RepoError("bundle_failed", "The bundle copied out of the sandbox is not a git bundle.")
    return data


# --------------------------------------------------------------------------------------------- on the host


@dataclass(frozen=True, slots=True)
class PushOutcome:
    commit_sha: str
    already_there: bool
    """The branch already pointed at this commit on the remote (a retried push): nothing was sent."""


async def push_bundle(
    bundle: Path,
    *,
    repository: str,
    base_sha: str,
    branch: str,
    token: SecretStr | None,
    git_url: str = "https://github.com",
    timeout_s: float = HOST_GIT_TIMEOUT_S,
) -> PushOutcome:
    """Push ``branch`` from ``bundle`` to ``<git_url>/<repository>.git`` without a sandbox (D-15).

    In a temporary bare repository: fetch ``base_sha`` (depth 1), fetch the branch from the bundle, check it is a
    descendant of ``base_sha``, then push it. Refuses (``branch_exists``) when the branch exists on the remote with a
    different commit; never forces. A retried push of the same commit succeeds without sending anything. ``token``
    may be None only for remotes that need no authentication (tests, local mirrors). The temporary repository is
    always removed.
    """
    check_repository(repository)
    check_sha(base_sha)
    check_branch(branch)
    remote = remote_url(git_url, repository)
    secret = token.get_secret_value() if token is not None else ""
    return await asyncio.to_thread(_push, bundle, remote, base_sha, branch, secret, timeout_s)


def _git_env(home: Path, remote: str, token: str) -> dict[str, str]:
    """A minimal environment: no user or system git config, no prompts, the token only as a URL-scoped header."""
    config = {
        "core.hooksPath": "/dev/null",
        "credential.helper": "",
        "fetch.fsckObjects": "true",
        "transfer.fsckObjects": "true",
        "protocol.ext.allow": "never",
        "http.followRedirects": "false",
        "advice.detachedHead": "false",
    }
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        config[f"http.{remote}.extraHeader"] = f"Authorization: Basic {basic}"
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "LANG": "C",
        "LC_ALL": "C",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "/bin/false",  # never ask; a missing or bad token fails instead of hanging
        "GCM_INTERACTIVE": "never",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_COUNT": str(len(config)),
    }
    for n, (key, value) in enumerate(config.items()):
        env[f"GIT_CONFIG_KEY_{n}"] = key
        env[f"GIT_CONFIG_VALUE_{n}"] = value
    return env


def _push(bundle: Path, remote: str, base_sha: str, branch: str, token: str, timeout_s: float) -> PushOutcome:
    if not bundle.is_file():
        raise RepoError("bundle_missing", "The change's bundle is missing.")
    bundle = bundle.resolve()
    ref = f"refs/heads/{branch}"
    workdir = Path(tempfile.mkdtemp(prefix="cf-push-"))
    repo = workdir / "repo.git"
    env = _git_env(workdir, remote, token)

    def git(*args: str, code: str, message: str) -> str:
        try:
            done = subprocess.run(  # noqa: S603 - fixed git argv; no shell, no secret in it
                ["git", *args],  # noqa: S607
                cwd=workdir,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise RepoError(code, f"{message} (timed out)", retryable=True) from None
        if done.returncode != 0:
            detail = scrub(done.stderr.strip() or done.stdout.strip(), token).splitlines()[-3:]
            suffix = f" ({' / '.join(detail)})" if detail else ""
            raise RepoError(code, f"{message}{suffix}"[:500])
        return done.stdout

    try:
        at = ("-C", str(repo))
        git("init", "-q", "--bare", str(repo), code="push_failed", message="Could not prepare the push.")
        git(*at, "remote", "add", "origin", remote, code="push_failed", message="Could not prepare the push.")
        git(
            *at,
            "fetch",
            "-q",
            "--no-tags",
            "--depth",
            "1",
            "origin",
            base_sha,
            code="push_fetch_failed",
            message="Could not fetch the base commit from the repository.",
        )
        git(
            *at,
            "fetch",
            "-q",
            "--no-tags",
            str(bundle),
            f"{ref}:{ref}",
            code="bundle_invalid",
            message="The change's bundle could not be read.",
        )
        commit = git(
            *at,
            "rev-parse",
            "--verify",
            f"{ref}^{{commit}}",
            code="bundle_invalid",
            message="The bundle has no branch.",
        ).strip()
        check_sha(commit)
        if commit == base_sha:
            raise RepoError("bundle_invalid", "The bundle's branch holds no change.")
        git(
            *at,
            "merge-base",
            "--is-ancestor",
            base_sha,
            commit,
            code="bundle_invalid",
            message="The bundle's branch does not start from the base commit.",
        )

        listed = git(
            *at, "ls-remote", "--heads", "origin", ref, code="push_failed", message="Could not list the branches."
        )
        existing = next((line.split()[0] for line in listed.splitlines() if line.endswith(f"\t{ref}")), None)
        if existing == commit:
            log.info("push_already_done", branch=branch, sha=commit)
            return PushOutcome(commit_sha=commit, already_there=True)
        if existing is not None:
            raise RepoError("branch_exists", f"The branch {branch} already exists with other commits.")
        # Never forced. Also refused if someone created the branch since ls-remote (not a fast-forward).
        git(*at, "push", "-q", "--no-verify", "origin", f"{ref}:{ref}", code="push_failed", message="The push failed.")
        log.info("pushed", branch=branch, sha=commit)
        return PushOutcome(commit_sha=commit, already_there=False)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
