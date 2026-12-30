"""Small shared pieces for running git safely: validation of names, URLs and ids, and output scrubbing."""

from __future__ import annotations

import re
import shlex
from collections.abc import Mapping

from pydantic import TypeAdapter, ValidationError

from codefactory.contracts import REPOSITORY_PATTERN, BranchName
from codefactory.core import RepoError, redact_text, split_url
from codefactory.repo.base import CommandOutcome

SHA = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
_REPOSITORY = re.compile(REPOSITORY_PATTERN)
_BRANCH: TypeAdapter[str] = TypeAdapter(BranchName)

# Options for every git command Code Factory runs itself. The repository's own config must not run anything or change
# what is recorded: no hooks, no signing, no credential helpers, no pager. Nor may that of the home it runs in, which
# on a user's own machine can be theirs.
GIT = (
    "GIT_CONFIG_GLOBAL=/dev/null git -c core.hooksPath=/dev/null -c commit.gpgsign=false -c tag.gpgsign=false"
    " -c credential.helper= -c core.pager=cat"
)

AUTHOR_NAME = "Code Factory"
AUTHOR_EMAIL = "codefactory@users.noreply.github.com"
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
FIRST_COMMIT_ENV: Mapping[str, str] = {
    f"GIT_{who}_{what}": value
    for who in ("AUTHOR", "COMMITTER")
    for what, value in (("NAME", AUTHOR_NAME), ("EMAIL", AUTHOR_EMAIL), ("DATE", "2026-01-01T00:00:00Z"))
}
FIRST_COMMIT_ARGS = ("commit-tree", "--no-gpg-sign", EMPTY_TREE, "-m", "Initial commit")
FIRST_COMMIT = "509b0ecdf19c152bc9e9a6a037036a864031db55"
"""What a task on an empty repository starts from: a commit without files (D-75). It is the same everywhere, so it is
made once more where the change is pushed, and nothing has to be believed about it."""


def check_branch(branch: str) -> str:
    """``branch`` if it is a safe branch name (``contracts.BranchName``), else ``RepoError(bad_branch)``."""
    try:
        _BRANCH.validate_python(branch)
    except ValidationError:
        raise RepoError("bad_branch", "The branch name is not allowed.") from None
    # The rest of git's per-component rules (git check-ref-format).
    if branch == "HEAD" or any(part.startswith(".") or part.endswith(".lock") for part in branch.split("/")):
        raise RepoError("bad_branch", "The branch name is not allowed.")
    return branch


def check_sha(sha: str) -> str:
    if not SHA.match(sha):
        raise RepoError("bad_commit", "The commit id is not a full git object id.")
    return sha


def check_repository(repository: str) -> str:
    if not _REPOSITORY.match(repository):
        raise RepoError("bad_repository", "The repository must be owner/name.")
    return repository


def remote_url(git_url: str, repository: str) -> str:
    """``<git_url>/<owner>/<name>.git``. Refuses credentials in the URL and schemes other than https, http, git, ssh
    and file (or an absolute path, for tests and local mirrors)."""
    check_repository(repository)
    base = git_url.rstrip("/")
    if base.startswith("/"):
        return f"{base}/{repository}.git"
    parts = split_url(base)
    if parts.scheme not in ("https", "http", "git", "ssh", "file"):
        raise RepoError("bad_git_url", "The git URL must be https, http, git, ssh, file or an absolute path.")
    if parts.username or parts.password or "@" in parts.netloc:
        raise RepoError("bad_git_url", "The git URL must not contain credentials.")
    if parts.query or parts.fragment:
        raise RepoError("bad_git_url", "The git URL must not have a query or fragment.")
    return f"{base}/{repository}.git"


def scrub(text: str, *secrets: str) -> str:
    """Remove the given secrets, then anything else that looks like one."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return redact_text(text)


def failure(outcome: CommandOutcome, code: str, message: str, *secrets: str) -> RepoError:
    """A ``RepoError`` with the last lines of the command's output (scrubbed)."""
    detail = scrub((outcome.stderr or outcome.stdout).strip(), *secrets).splitlines()[-3:]
    if outcome.timed_out:
        detail = ["timed out", *detail]
    suffix = f" ({' / '.join(detail)})" if detail else ""
    return RepoError(code, f"{message}{suffix}"[:500])


def ok(outcome: CommandOutcome) -> bool:
    return outcome.exit_code == 0 and not outcome.timed_out


def q(value: str) -> str:
    return shlex.quote(value)
