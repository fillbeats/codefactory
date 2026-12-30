"""The ``RepoSource`` protocol and what it works with (brief §4.3)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal, Protocol

from pydantic import SecretStr


class CommandOutcome(Protocol):
    """The result of a command run in the sandbox."""

    @property
    def exit_code(self) -> int | None:
        """None when the command did not finish (for example on timeout)."""
        ...

    @property
    def stdout(self) -> str: ...

    @property
    def stderr(self) -> str: ...

    @property
    def timed_out(self) -> bool: ...


class SandboxFiles(Protocol):
    """File and command access to a sandbox. Structurally the same as ``codefactory.agent.AgentWorkspace``, so the
    runner passes the agent's workspace straight in; ``repo`` never imports ``agent`` or ``openhands``."""

    @property
    def workdir(self) -> str: ...

    async def upload(self, source: Path | bytes, destination: str) -> None:
        """Copy a local file (or bytes) to an absolute path in the sandbox."""
        ...

    async def execute(self, command: str, *, cwd: str | None = None, timeout_s: float = 600) -> CommandOutcome:
        """Run a shell command. ``cwd`` defaults to ``workdir``."""
        ...

    async def download(self, path: str) -> bytes:
        """Read a file at an absolute path in the sandbox (step 2: the delivery bundle)."""
        ...


@dataclass(frozen=True, slots=True)
class RepoBaseline:
    """Where the repository is in the sandbox, and the commit the agent's diff is measured against."""

    workdir: str
    baseline_sha: str
    """The commit the diff is measured against: the ``codefactory: baseline`` commit for local sources (it exists only
    inside the sandbox), the cloned ``HEAD`` for GitHub sources."""
    had_git: bool
    """Whether the source already was a git repository (otherwise one was initialised in the sandbox)."""
    branch: str | None = None
    """The branch checked out at the baseline, when the source knows it (GitHub: the base branch)."""
    base_branch: str | None = None
    """When the checkout is a work branch (a pull request's), the branch it merges into, fetched as
    ``origin/<base_branch>``; None otherwise or when it could not be fetched."""
    base_tip: str | None = None
    """The commit ``origin/<base_branch>`` was at when fetched: a merge of it becomes the commit's second parent."""
    empty: bool = False
    """The repository had nothing in it: the baseline is a first commit without files (D-75)."""


class RepoSource(Protocol):
    """Puts a repository into a sandbox and records the baseline."""

    async def materialize(self, target: SandboxFiles, *, workdir: str) -> RepoBaseline: ...


@dataclass(frozen=True, slots=True)
class GitToken:
    """A short-lived GitHub installation token for one repository (step 2). Never log or store it."""

    token: SecretStr
    expires_at: datetime


class GitTokenProvider(Protocol):
    """Issues GitHub tokens for a user's repository. The real one asks Superfill's broker
    (``POST /api/internal/github/token``), which checks the user's own access to the repository first.

    Raises ``RepoError``: ``broker_unavailable`` (retryable), ``repo_forbidden``, ``not_connected``,
    ``repo_not_installed``, ``github_not_configured``.
    """

    async def repo_token(
        self, *, user_id: str, connection_id: str, repository: str, access: Literal["pull", "push"]
    ) -> GitToken: ...
