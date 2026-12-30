"""Delivery: commit the agent's change in the sandbox, keep it as a git bundle, push it later from the host (D-15).

In the sandbox (``commit_change``, ``bundle_change``) git runs with the repository's hooks, signing and credential
helpers switched off. On the host (``push_bundle``) git only ever works in a temporary *bare* repository: nothing is
checked out, so no hook, filter or attribute from the repository runs here. The push token travels only in the
environment of the git processes (``GIT_CONFIG_*``), scoped to the remote's URL: never in argv, config files, the
remote URL, logs or error messages. Pushes never force.

Like a developer, a push builds on whatever is on GitHub (contracts 1.7.0, D-18):
- a branch that still points at the commit the task started from gets a plain fast-forward;
- a branch the task continued on that moved since (someone pushed) gets the change replayed on top of its new tip
  (``git merge-tree`` and ``git commit-tree`` in the bare repository: three-way, nothing checked out, built-in merge
  drivers only); if both changed the same lines the push stops with ``branch_conflict``;
- a new branch whose name was taken meanwhile is pushed under the next free name (``<branch>-2``, ``-3``…);
- a repository that was empty gets its first commit, without files, on the base branch first: a pull request needs a
  branch to go into (D-75). If somebody has begun it meanwhile, the change goes on top of that.
Nobody's commits are ever overwritten.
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
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from pydantic import SecretStr

from codefactory.contracts import HIDDEN_CHECKS_DIRNAME
from codefactory.core import RepoError, get_logger, mask_keys
from codefactory.repo.base import SandboxFiles
from codefactory.repo.gitutil import (
    AUTHOR_EMAIL,
    AUTHOR_NAME,
    FIRST_COMMIT,
    FIRST_COMMIT_ARGS,
    FIRST_COMMIT_ENV,
    GIT,
    check_branch,
    check_repository,
    check_sha,
    failure,
    ok,
    q,
    remote_url,
    scrub,
)

log = get_logger(__name__)

BRANCH_PREFIX = "codefactory/"
SLUG_CHARS = 30
MAX_BUNDLE_BYTES = 100 * 1024 * 1024
STAGING_DIR = "/tmp"  # noqa: S108 - a path inside the sandbox, not on this machine
HOST_GIT_TIMEOUT_S = 300.0
MAX_BUNDLE_HEADER_LINES = 1000

_AUTHOR_ENV = (
    f"GIT_AUTHOR_NAME={q(AUTHOR_NAME)} GIT_AUTHOR_EMAIL={AUTHOR_EMAIL} "
    f"GIT_COMMITTER_NAME={q(AUTHOR_NAME)} GIT_COMMITTER_EMAIL={AUTHOR_EMAIL}"
)


# --------------------------------------------------------------------------------------------- names and messages


def default_branch(prompt: str, task_id: str) -> str:
    """``codefactory/<slug of the prompt, at most 30 chars>-<first 8 chars of the task id>``."""
    slug = re.sub(r"[^a-z0-9]+", "-", mask_keys(prompt).lower()).strip("-")[:SLUG_CHARS].strip("-") or "change"
    short = re.sub(r"[^a-z0-9]+", "", task_id.lower())[:8] or "task"
    return check_branch(f"{BRANCH_PREFIX}{slug}-{short}")


def default_commit_message(prompt: str, task_id: str) -> str:
    """First line of the prompt as the subject (at most 72 chars), the full prompt as the body, and the task id.
    A key or password in the prompt stays out of it: it would be in the repository's history for ever."""
    text = mask_keys(prompt).strip()
    first = text.splitlines()[0].strip() if text else "Code Factory change"
    subject = first if len(first) <= 72 else first[:71].rstrip() + "…"
    body = text if text != first else ""
    parts = [subject, body[:1500].rstrip(), f"Code Factory task: {task_id}"]
    return "\n\n".join(part for part in parts if part) + "\n"


# --------------------------------------------------------------------------------------------- in the sandbox


async def merged_parent(target: SandboxFiles, *, workdir: str, base_sha: str, merge_from: str) -> str | None:
    """``merge_from`` when the agent merged it: a merge it left staged (``MERGE_HEAD``, the usual way: it does not
    commit) or one it committed. None when it did not, or when ``base_sha`` already holds it (nothing to merge)."""
    base, other = check_sha(base_sha), check_sha(merge_from)
    probe = await target.execute(
        f"if {GIT} merge-base --is-ancestor {other} {base}; then echo contained; fi; "
        f"if {GIT} merge-base --is-ancestor {other} HEAD; then echo committed; fi; "
        f"{GIT} rev-parse -q --verify MERGE_HEAD || true",
        cwd=workdir,
        timeout_s=60,
    )
    if not ok(probe):
        raise failure(probe, "commit_failed", "Could not read the state of the merge.")
    words = probe.stdout.split()
    if "contained" in words:
        return None
    return other if "committed" in words or other in words else None


async def commit_change(
    target: SandboxFiles,
    *,
    workdir: str,
    branch: str,
    message: str,
    base_sha: str | None = None,
    merge_parent: str | None = None,
    tree: str | None = None,
) -> str:
    """Commit the already-staged index (or ``tree``) on a new ``branch`` and return the commit id.

    With ``tree`` (what ``collect_diff`` took the diff of) the commit holds that tree and nothing else, whatever
    happened to the index since: a process the agent left running could otherwise add to the change after the user's
    diff was made.

    The index must hold the change (the runner's ``collect_diff`` ran ``git add -A``). With ``base_sha`` the branch
    starts from that commit whatever the agent did to ``HEAD`` (a soft reset keeps the index), so the result is
    exactly one commit on top of the base. A merge the agent left unfinished is forgotten first (git refuses a soft
    reset in the middle of one); with ``merge_parent`` (what ``merged_parent`` found) the commit is a merge commit
    with that second parent, so GitHub sees the merge (a pull request's conflicts are resolved by it, not squashed
    in). ``.cf-hidden/`` is never committed. Fixed author, no hooks, no signing.
    """
    check_branch(branch)
    if not message.strip():
        raise RepoError("commit_failed", "The commit message is empty.")
    if merge_parent is not None and base_sha is None:
        raise RepoError("commit_failed", "A merge commit needs the commit it starts from.")
    if tree is not None and base_sha is None:
        raise RepoError("commit_failed", "A tree needs the commit it starts from.")
    steps: list[str] = []
    if base_sha is not None:
        steps.append(
            'rm -f "$(' + GIT + ' rev-parse --git-path MERGE_HEAD)" "$(' + GIT + ' rev-parse --git-path MERGE_MSG)" '
            '"$(' + GIT + ' rev-parse --git-path MERGE_MODE)" "$(' + GIT + ' rev-parse --git-path AUTO_MERGE)"'
        )
        steps.append(f"{GIT} reset -q --soft {check_sha(base_sha)}")
    steps += [
        f"{GIT} switch -q -C {q(branch)}",
        # .cf-hidden/ as it is in the base (normally absent): hidden checks never enter the commit.
        f"{GIT} reset -q HEAD -- {q(HIDDEN_CHECKS_DIRNAME)}",
    ]
    if base_sha is not None and (merge_parent is not None or tree is not None):
        parents = " ".join(f"-p {check_sha(p)}" for p in (base_sha, merge_parent) if p is not None)
        steps += [
            f"cf_tree={check_sha(tree)}" if tree is not None else f"cf_tree=$({GIT} write-tree)",
            f'cf_commit=$({_AUTHOR_ENV} {GIT} commit-tree --no-gpg-sign "$cf_tree" {parents} -m {q(message)})',
            f'{GIT} reset -q --soft "$cf_commit"',
        ]
    else:
        steps.append(f"{_AUTHOR_ENV} {GIT} commit -q --no-verify --no-edit --cleanup=verbatim -m {q(message)}")
    steps.append(f"{GIT} rev-parse HEAD")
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
    expected_sha: str | None = None,
) -> bytes:
    """``git bundle create`` of ``base_sha..refs/heads/<branch>`` (and not a merge commit's second parent), copied out
    of the sandbox, then deleted there.

    With ``expected_sha`` it refuses (``change_modified``) unless the branch still points at exactly that commit:
    the checks run code the agent wrote, which could otherwise amend the branch after the diff was taken."""
    check_sha(base_sha)
    check_branch(branch)
    ref = q("refs/heads/" + branch)
    guard = ""
    if expected_sha is not None:
        check_sha(expected_sha)
        guard = f'test "$({GIT} rev-parse --verify {q("refs/heads/" + branch + "^{commit}")})" = {expected_sha} && '
    path = f"{staging_dir.rstrip('/')}/cf-bundle-{uuid.uuid4().hex}.bundle"
    try:
        if guard:
            same = await target.execute(guard + "true", cwd=workdir, timeout_s=60)
            if not ok(same):
                raise RepoError("change_modified", "The branch changed after the diff was taken (during the checks).")
        # A merge commit's second parent is on GitHub already (the base branch): it is a prerequisite of the bundle,
        # not part of it, which keeps the base branch's history (and a shallow clone's missing parents) out.
        made = await target.execute(
            f"cf_merged=$({GIT} rev-parse -q --verify {ref}^2 || true) && "
            f'{GIT} bundle create -q {q(path)} {ref} ^{base_sha} ${{cf_merged:+"^$cf_merged"}} && wc -c < {q(path)}',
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


MAX_NAME_TRIES = 20
MAX_PUSH_TRIES = 3


@dataclass(frozen=True, slots=True)
class PushOutcome:
    commit_sha: str
    """The commit now on the branch: the bundle's, or its replay on top of the branch's new tip."""
    already_there: bool
    """The branch already pointed at this commit on the remote (a retried push): nothing was sent."""
    branch: str = ""
    """The branch pushed to: the one asked for, or the next free name when that was taken by other work."""
    rebased_onto: str | None = None
    """The branch had moved: the change was replayed on top of this commit."""


async def push_bundle(
    bundle: Path,
    *,
    repository: str,
    base_sha: str,
    branch: str,
    token: SecretStr | None,
    git_url: str = "https://github.com",
    timeout_s: float = HOST_GIT_TIMEOUT_S,
    expected_sha: str | None = None,
    updates_existing: bool = False,
    expected_files: Sequence[str] | None = None,
    base_branch: str | None = None,
) -> PushOutcome:
    """Push ``branch`` from ``bundle`` to ``<git_url>/<repository>.git`` without a sandbox (D-15, D-18).

    In a temporary bare repository: fetch ``base_sha`` (depth 1), fetch the branch from the bundle, check it is a
    descendant of ``base_sha``, then push it on top of what the remote has (see the module docstring): a fast-forward,
    a replay onto the branch's new tip when ``updates_existing`` (the task continued on that branch), or the next free
    name for a new branch whose name was taken. Never forces. A retried push of the same change succeeds without
    sending anything. ``expected_files``: the changed files the user was shown; the commit's own are worked out here,
    outside the sandbox, and must be the same (``change_modified``). ``token`` may be None only for remotes that need
    no authentication (tests, local mirrors). ``base_branch``: where the first commit of an empty repository goes. The
    temporary repository is always removed.
    """
    check_repository(repository)
    check_sha(base_sha)
    check_branch(branch)
    remote = remote_url(git_url, repository)
    secret = token.get_secret_value() if token is not None else ""
    if expected_sha is not None:
        check_sha(expected_sha)
    return await asyncio.to_thread(
        _push,
        bundle,
        remote,
        base_sha,
        branch,
        secret,
        timeout_s,
        expected_sha,
        updates_existing,
        None if expected_files is None else frozenset(expected_files),
        check_branch(base_branch) if base_branch is not None else None,
    )


def bundle_prerequisites(bundle: Path) -> list[str]:
    """The commits a bundle needs (its header's ``-<sha>`` lines): the base, and a merge commit's second parent."""
    found: list[str] = []
    try:
        with bundle.open("rb") as handle:
            handle.readline()  # "# v2 git bundle" / "# v3 git bundle"
            for _ in range(MAX_BUNDLE_HEADER_LINES):
                line = handle.readline()
                if not line or line == b"\n":
                    break
                if line.startswith(b"-"):
                    words = line[1:].split(maxsplit=1)
                    found.append(words[0].decode("ascii", "replace") if words else "")
    except OSError as error:
        raise RepoError("bundle_invalid", "The change's bundle could not be read.") from error
    try:
        return [check_sha(sha) for sha in found]
    except RepoError as error:
        raise RepoError("bundle_invalid", "The change's bundle could not be read.") from error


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
        # The bundle comes from the sandbox. A file of 500 MB of zeros is 0.5 MB in it, and git reads a file whole into
        # memory unless it is "big": from this size on it streams it (measured: 5 MB of memory instead of 505).
        "core.bigFileThreshold": "16m",
        "pack.threads": "1",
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


_TRANSIENT = (
    "could not resolve host",
    "failed to connect",
    "connection timed out",
    "connection reset",
    "operation timed out",
    "rpc failed",
    "early eof",
    "the remote end hung up unexpectedly",
    "returned error: 500",
    "returned error: 502",
    "returned error: 503",
    "returned error: 504",
    "temporary failure",
)


_FOUND_AT = re.compile(r"\bpath: (\S{1,300})")
_ALLOW_IT = re.compile(r"https://\S{1,300}/unblock-secret/\S{1,200}")
_RULE = re.compile(r"(?m)^remote: {1,5}- ([A-Z][^\n]{5,200})$")
_TOO_LARGE = re.compile(r"File (\S{1,300}) is (\S{1,20} [KMG]B); this exceeds")


def refusal(stderr: str, branch: str) -> RepoError | None:
    """What GitHub says when it does not take a push, as something the user can act on (D-76). Its own words stand far
    above the last lines, which only say "failed to push some refs"."""
    text = stderr.lower()
    if "push cannot contain secrets" in text or "gh009" in text:
        places = ", ".join(dict.fromkeys(_FOUND_AT.findall(stderr))) or "see the diff"
        allow = _ALLOW_IT.search(stderr)
        then = f" If it is not a real one, allow it at {allow[0]} and resume the task." if allow else ""
        return RepoError(
            "push_has_key",
            f"GitHub found a key or password in the change and did not take it: {places[:200]}. Nothing was pushed."
            f"{then}",
        )
    if "without `workflows` permission" in text:
        return RepoError(
            "workflows_not_allowed",
            "The change adds or edits a file in .github/workflows, and Code Factory's GitHub App has no permission for "
            "that. Nothing was pushed. Whoever runs the App can give it the permission Workflows (read and write), and "
            "you accept it on GitHub; then resume the task. Or ask for the change without that file.",
        )
    if "archived so it is read-only" in text:
        return RepoError(
            "repository_archived", "The repository is archived on GitHub: nobody can push to it. Nothing was pushed."
        )
    if large := _TOO_LARGE.search(stderr):
        return RepoError(
            "file_too_large",
            f"{large[1]} is {large[2]}, and GitHub takes no file over 100 MB. Nothing was pushed: ask for the change "
            "without it.",
        )
    if "protected branch" in text or "protected-branch" in text:
        return RepoError(
            "branch_protected",
            f"GitHub's branch protection does not allow pushing straight to {branch}. Nothing was pushed: deliver it "
            "as a pull request instead.",
        )
    if "gh013" in text or "repository rule violations" in text:
        rules = " ".join(dict.fromkeys(rule.strip() for rule in _RULE.findall(stderr)))[:300]
        said = f"The repository's rules on GitHub do not allow this push to {branch}. Nothing was pushed. {rules}"
        return RepoError("push_against_rules", said.strip())
    if "write access to repository not granted" in text or re.search(r"permission to \S+ denied", text):
        return RepoError(
            "push_forbidden",
            "Code Factory's GitHub App may not write to this repository. Nothing was pushed. Check on GitHub that the "
            "App is installed on it with Contents (read and write), then resume the task.",
        )
    return None


def _transient(stderr: str) -> bool:
    text = stderr.lower()
    return any(marker in text for marker in _TRANSIENT)


def _push(
    bundle: Path,
    remote: str,
    base_sha: str,
    branch: str,
    token: str,
    timeout_s: float,
    expected_sha: str | None = None,
    updates_existing: bool = False,
    expected_files: frozenset[str] | None = None,
    base_branch: str | None = None,
) -> PushOutcome:
    if not bundle.is_file():
        raise RepoError("bundle_missing", "The change's bundle is missing.")
    bundle = bundle.resolve()
    ref = f"refs/heads/{branch}"
    workdir = Path(tempfile.mkdtemp(prefix="cf-push-"))
    repo = workdir / "repo.git"
    env = _git_env(workdir, remote, token)

    def run(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603 - fixed git argv; no shell, no secret in it
            ["git", *args],  # noqa: S607
            cwd=workdir,
            env=env,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )

    def git(*args: str, code: str, message: str, stdin: str | None = None) -> str:
        try:
            done = run(*args, stdin=stdin)
        except subprocess.TimeoutExpired:
            raise RepoError(code, f"{message} (timed out)", retryable=True) from None
        if done.returncode != 0:
            detail = scrub(done.stderr.strip() or done.stdout.strip(), token).splitlines()[-3:]
            suffix = f" ({' / '.join(detail)})" if detail else ""
            # Network blips and GitHub 5xx are worth another try; the bundle is still there (review finding 5).
            raise RepoError(code, f"{message}{suffix}"[:500], retryable=_transient(done.stderr))
        return done.stdout

    try:
        at = ("-C", str(repo))
        git("init", "-q", "--bare", str(repo), code="push_failed", message="Could not prepare the push.")
        git(*at, "remote", "add", "origin", remote, code="push_failed", message="Could not prepare the push.")
        first = base_sha == FIRST_COMMIT  # the repository was empty when the task started
        if first:
            env.update(FIRST_COMMIT_ENV)
            git(*at, "mktree", stdin="", code="push_failed", message="Could not prepare the push.")
            git(*at, *FIRST_COMMIT_ARGS, code="push_failed", message="Could not prepare the push.")
            for name in FIRST_COMMIT_ENV:
                del env[name]
        else:
            git(
                *at, "fetch", "-q", "--no-tags", "--depth", "1", "origin", base_sha,
                code="push_fetch_failed", message="Could not fetch the base commit from the repository.",
            )  # fmt: skip
        extra = [sha for sha in bundle_prerequisites(bundle) if sha != base_sha]
        if len(extra) > 1:
            raise RepoError("bundle_invalid", "The bundle needs more than the base and one merged commit.")
        for sha in extra:  # a merge commit's second parent (the base branch it merged): on GitHub already
            git(
                *at, "fetch", "-q", "--no-tags", "--depth", "1", "origin", sha,
                code="push_fetch_failed", message="Could not fetch the merged commit from the repository.",
            )  # fmt: skip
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
        if expected_sha is not None and commit != expected_sha:
            raise RepoError("change_modified", "The prepared change is not the commit that was approved.")
        parents = git(
            *at, "rev-list", "--parents", "-n", "1", commit, code="bundle_invalid", message="The bundle has no parent."
        ).split()[1:]
        if not parents or len(parents) > 2:
            raise RepoError(
                "bundle_invalid", "The prepared change is not one commit, or one merge commit, on the base."
            )
        parent = parents[0]
        merged_in = [check_sha(p) for p in parents[1:]]  # a merge commit's second parent, kept when replayed
        if expected_sha is not None and parent != base_sha:
            raise RepoError("bundle_invalid", "The prepared change is not one commit on the base.")
        git(
            *at,
            "merge-base",
            "--is-ancestor",
            base_sha,
            commit,
            code="bundle_invalid",
            message="The bundle's branch does not start from the base commit.",
        )

        if expected_files is not None:
            changed = git(
                *at, "-c", "core.quotepath=off", "diff", "--no-renames", "--name-only", base_sha, commit,
                code="bundle_invalid", message="Could not read what the change contains.",
            )  # fmt: skip
            if others := (frozenset(changed.split("\n")) - {""}) ^ expected_files:
                log.warning("change_not_as_reviewed", files=len(others))
                raise RepoError("change_modified", "The prepared change is not the one that was shown for approval.")

        def tips(*refs: str) -> dict[str, str]:
            listed = git(
                *at, "ls-remote", "--heads", "origin", *refs, code="push_failed", message="Could not list the branches."
            )
            found: dict[str, str] = {}
            for line in listed.splitlines():
                sha, _, name = line.partition("\t")
                if name in refs:
                    found[name] = sha.strip()
            return found

        def tree_of(rev: str) -> str:
            return git(
                *at, "rev-parse", "--verify", f"{rev}^{{tree}}", code="push_failed", message="Could not read a commit."
            ).strip()

        def replay_onto(tip: str, where: str) -> str | None:
            """The bundle's change (base_sha..commit) replayed on top of ``tip``; None when ``tip`` already holds it."""
            git(
                *at, "fetch", "-q", "--no-tags", "--depth", "1", "origin", tip,
                code="push_fetch_failed", message="Could not fetch the branch's latest commit.",
            )  # fmt: skip
            merged = run(*at, "merge-tree", "--write-tree", "--no-messages", f"--merge-base={base_sha}", tip, commit)
            if merged.returncode == 1:
                raise RepoError(
                    "branch_conflict",
                    f"Someone pushed to {where} after the task started and changed the same lines. Nothing was pushed "
                    "and nothing was overwritten: ask Code Factory to redo the change on the branch as it is now.",
                )
            if merged.returncode != 0:  # git before 2.40 does not know --merge-base
                log.error("replay_failed", exit_code=merged.returncode, git=scrub(merged.stderr[:300], token))
                raise RepoError("push_failed", "Could not combine the change with the branch's latest commits.")
            tree = merged.stdout.split()[0] if merged.stdout.split() else ""
            if tree == tree_of(tip):
                return None  # a retried push whose replay is already on the branch
            meta = git(
                *at, "show", "-s", "--format=%an%x00%ae%x00%aI%x00%B", commit,
                code="push_failed", message="Could not read the change's commit.",
            ).split("\x00", 3)  # fmt: skip
            name, email, date, body = [*meta, "", "", "", ""][:4]
            for who in ("AUTHOR", "COMMITTER"):  # the date too: tried again, it is the same commit
                env.update({f"GIT_{who}_NAME": name, f"GIT_{who}_EMAIL": email, f"GIT_{who}_DATE": date})
            second = [arg for sha in merged_in for arg in ("-p", sha)]
            replayed = git(
                *at, "commit-tree", check_sha(tree), "-p", tip, *second, "-F", "-",
                code="push_failed", message="Could not record the combined change.", stdin=body,
            ).strip()  # fmt: skip
            return check_sha(replayed)

        begun_on: str | None = None
        if first and base_branch is not None and base_branch != branch:
            base_ref = f"refs/heads/{base_branch}"
            for _ in range(2):  # the second time when somebody was faster
                heads = git(
                    *at, "ls-remote", "--heads", "origin", code="push_failed", message="Could not list branches."
                )
                if heads.strip():
                    break
                sent = run(*at, "push", "-q", "--no-verify", "origin", f"{base_sha}:{base_ref}")
                if sent.returncode != 0 and _transient(sent.stderr):
                    raise RepoError("push_failed", "Could not begin the empty repository.", retryable=True)
            tip = tips(base_ref).get(base_ref)
            if tip is None:
                raise RepoError(
                    "push_failed",
                    f"The repository was empty when the task started. Now it has other branches, but no {base_branch}: "
                    "start the task again.",
                )
            if tip != base_sha:
                replayed = replay_onto(tip, base_branch)
                if replayed is None:
                    raise RepoError("nothing_to_push", f"{base_branch} holds exactly this change already.")
                commit, base_sha, begun_on = replayed, tip, tip

        target_branch = branch
        for attempt in range(MAX_PUSH_TRIES):
            target_ref = f"refs/heads/{target_branch}"
            existing = tips(target_ref).get(target_ref)
            to_push, onto = commit, begun_on
            if existing == commit:
                log.info("push_already_done", branch=target_branch, sha=commit)
                return PushOutcome(commit_sha=commit, already_there=True, branch=target_branch)
            if existing is not None and existing != base_sha:
                if updates_existing:
                    replayed = replay_onto(existing, target_branch)
                    if replayed is None:
                        log.info("push_already_done", branch=target_branch, sha=existing)
                        return PushOutcome(commit_sha=existing, already_there=True, branch=target_branch)
                    to_push, onto = replayed, existing
                else:
                    target_branch = _free_name(branch, tips, commit)
                    target_ref = f"refs/heads/{target_branch}"
                    if tips(target_ref).get(target_ref) == commit:
                        return PushOutcome(commit_sha=commit, already_there=True, branch=target_branch)
            # Never forced: refused when the branch moved since it was listed; then list again and build on it.
            pushed = run(*at, "push", "-q", "--no-verify", "origin", f"{to_push}:{target_ref}")
            if pushed.returncode == 0:
                log.info("pushed", branch=target_branch, sha=to_push, replayed=onto is not None)
                return PushOutcome(commit_sha=to_push, already_there=False, branch=target_branch, rebased_onto=onto)
            stderr = pushed.stderr.lower()
            if refused := refusal(scrub(pushed.stderr, token), target_branch):
                raise refused
            moved = "non-fast-forward" in stderr or "fetch first" in stderr
            if not moved or attempt == MAX_PUSH_TRIES - 1:
                detail = scrub(pushed.stderr.strip() or pushed.stdout.strip(), token).splitlines()[-3:]
                suffix = f" ({' / '.join(detail)})" if detail else ""
                raise RepoError("push_failed", f"The push failed.{suffix}"[:500], retryable=_transient(pushed.stderr))
            log.info("push_branch_moved", branch=target_branch, attempt=attempt + 1)
        raise RepoError("push_failed", "The push failed.")  # pragma: no cover - the loop returns or raises
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _free_name(branch: str, tips: Callable[..., dict[str, str]], commit: str) -> str:
    """``branch`` is taken by other work: the first of ``<branch>-2`` … ``-20`` that is free or already holds
    ``commit`` (a retried push)."""
    names = [check_branch(f"{branch}-{n}") for n in range(2, MAX_NAME_TRIES + 1)]
    taken = tips(*(f"refs/heads/{name}" for name in names))
    for name in names:
        sha = taken.get(f"refs/heads/{name}")
        if sha is None or sha == commit:
            log.info("branch_name_taken", branch=branch, using=name)
            return name
    raise RepoError("branch_exists", f"The branch {branch} and the next {MAX_NAME_TRIES - 1} names are all taken.")
