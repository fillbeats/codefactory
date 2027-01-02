"""The models every Code Factory component agrees on (brief 01 §3.5, ARCHITECTURE.md §6).

Rules:
- Inputs (specs, profiles, limits) forbid unknown fields, so typos fail loudly.
- Outputs (events, results, handles) ignore unknown fields, so an older reader can read a newer record.
- Everything is frozen: build a new value with ``model_copy(update=...)`` instead of mutating one.
- Additive changes are fine. Renaming, removing or changing the meaning of a field needs a DECISIONS.md entry and a
  bump of ``CONTRACT_VERSION``.

This module imports nothing except Pydantic and the standard library.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)

CONTRACT_VERSION = "1.13.0"
"""Semantic version of these contracts. Bump the major part on any change that is not additive."""

SUMMARY_MAX_CHARS = 300
PREVIEWS_MAX = 8
PREVIEWS_ARTIFACT_DIR = "previews"
"""The task's screenshots among its artifacts: ``previews/<name>`` (1.8.0)."""
PREVIEWS_DIR = "/workspace/.cf-previews"
"""Where cf-preview saves screenshots in the sandbox: outside the repository, never part of the change (1.8.0)."""

HIDDEN_CHECKS_DIRNAME = ".cf-hidden"
"""Directory inside the workdir where ``TaskSpec.hidden_checks_dir`` is staged for the check stage."""


class _Input(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class _Value(BaseModel):
    # allow_inf_nan: JSON has no such numbers, so a record holding one could be written but never read again.
    model_config = ConfigDict(frozen=True, extra="ignore", allow_inf_nan=False)


Count = Annotated[int, Field(ge=0, le=2**53 - 1)]
"""A number of things, as every JSON reader can hold it."""


# ---------------------------------------------------------------------------------------------------------------
# Limits
# ---------------------------------------------------------------------------------------------------------------


class Limits(_Input):
    """Hard limits for one agent run. Profiles set defaults; a task can override single fields."""

    max_iterations: int = Field(default=200, ge=1, description="Agent steps per run, enforced by the agent-server.")
    max_budget_usd: float | None = Field(
        default=2.0, gt=0, description="Hard cost ceiling in USD, enforced by the agent-server. None means no ceiling."
    )
    max_wall_seconds: int = Field(
        default=1800, ge=1, description="Wall-clock limit for the agent run, enforced by the runner."
    )

    def with_overrides(self, overrides: LimitOverrides) -> Limits:
        """Return these limits with every field the overrides set replaced."""
        changes = {name: value for name, value in overrides.model_dump().items() if value is not None}
        return self.model_copy(update=changes)


class LimitOverrides(_Input):
    """Per-task changes to the profile's limits. A field left as None keeps the profile's value.

    A separate model rather than ``Limits`` itself, because "which fields did the task set" must survive a JSON round
    trip (queue, database). Pydantic's ``model_fields_set`` does not.
    """

    max_iterations: int | None = Field(default=None, ge=1, description="Overrides Limits.max_iterations when set.")
    max_budget_usd: float | None = Field(default=None, gt=0, description="Overrides Limits.max_budget_usd when set.")
    max_wall_seconds: int | None = Field(default=None, ge=1, description="Overrides Limits.max_wall_seconds when set.")


# ---------------------------------------------------------------------------------------------------------------
# Task input
# ---------------------------------------------------------------------------------------------------------------

DEFAULT_REPO_EXCLUDES: tuple[str, ...] = (
    "node_modules",
    ".venv",
    "dist",
    "build",
    ".next",
    "__pycache__",
    # Local secrets never go into the sandbox, where the agent and the model could read them (1.2.0).
    ".env",
    ".env.*",
)


class LocalRepoSource(_Input):
    """A repository in a directory on the machine running the runner. It is copied into the sandbox."""

    kind: Literal["local"] = Field(default="local", description="Discriminator. Required in JSON input.")
    path: str = Field(description="Absolute path on the machine running the runner.")
    exclude: list[str] = Field(
        default_factory=lambda: list(DEFAULT_REPO_EXCLUDES),
        description="Directory or file names skipped when copying the repository in.",
    )


REPOSITORY_PATTERN = r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}$"
"""``owner/name`` as GitHub allows it (the same rule Superfill's broker applies)."""

BRANCH_PATTERN = r"^[A-Za-z0-9._/-]{1,200}$"
"""Characters allowed in branch names. ``BranchName`` adds the rest of git's rules that matter here."""


def _check_branch(value: str) -> str:
    if ".." in value or "//" in value or value.startswith(("/", "-", ".")) or value.endswith(("/", ".", ".lock")):
        raise ValueError("not a valid branch name")
    return value


BranchName = Annotated[str, Field(pattern=BRANCH_PATTERN), AfterValidator(_check_branch)]
"""A conservative subset of git's branch-name rules: no ``..`` or ``//``, no leading ``/ - .``, no trailing
``/ .`` or ``.lock``."""


class GitHubRepoSource(_Input):
    """A GitHub repository, cloned inside the sandbox with a short-lived token from Superfill's broker (step 2).

    The broker issues the token for ``user_id``'s GitHub connection ``connection_id`` after checking, with the user's
    own GitHub identity, that the user may access ``repository`` (``POST /api/internal/github/token``).
    """

    kind: Literal["github"] = Field(default="github", description="Discriminator. Required in JSON input.")
    repository: str = Field(pattern=REPOSITORY_PATTERN, description="owner/name on GitHub.")
    base_branch: BranchName | None = Field(
        default=None, description="Branch to start from; None means the default branch."
    )
    work_branch: BranchName | None = Field(
        default=None,
        description="A branch to continue on (1.7.0): when it exists on GitHub the clone starts from its latest commit "
        "and the change is added on top of it, as a developer would on a pull request's branch. When it does not "
        "exist the clone starts from base_branch.",
    )
    user_id: str = Field(min_length=1, max_length=100, description="Superfill user the task acts for.")
    connection_id: str = Field(
        min_length=1, max_length=100, description="That user's Superfill GitHub connection (a UUID)."
    )


RepoSourceSpec = Annotated[LocalRepoSource | GitHubRepoSource, Field(discriminator="kind")]
"""Where the repository comes from. JSON input must always carry ``kind``."""


DeliveryMode = Literal["none", "branch", "pull_request"]


class Delivery(_Input):
    """What happens to the change once the run succeeded (step 2; ARCHITECTURE.md §4).

    The agent never commits or pushes. The runner commits the agent's changes on ``branch`` inside the sandbox and
    keeps them as a git bundle; the worker pushes that bundle (and opens the pull request) after approval.
    """

    mode: DeliveryMode = Field(
        default="none", description="none: keep the diff only; branch: push a branch; pull_request: push and open a PR."
    )
    branch: BranchName | None = Field(
        default=None,
        description='Branch to push. None means "codefactory/<slug>-<task id prefix>". It may be an existing branch '
        "(the change is added on top of it and its open pull request updates) or the base branch itself (pushed "
        "straight to it, when the user asked for that) (1.7.0).",
    )
    require_approval: bool = Field(
        default=True, description="Wait in awaiting_approval for the user to approve before pushing."
    )
    require_checks_pass: bool = Field(default=True, description="Deliver only when every check passed.")
    commit_message: str | None = Field(
        default=None, max_length=2000, description="Commit message; None derives one from the prompt."
    )
    pr_title: str | None = Field(default=None, max_length=200, description="Pull request title; None derives one.")
    draft: bool = Field(default=False, description="Open the pull request as a draft.")
    public_note: str | None = Field(
        default=None,
        min_length=1,
        max_length=2000,
        exclude_if=lambda value: value is None,  # an older machine refuses a field it does not know
        description="What GitHub is told instead of the prompt and the agent's answer: the branch name, commit "
        "message, pull request title and body are made from it. For a task whose prompt must not be published, such "
        "as the fix of a security flaw.",
    )


class TaskSpec(_Input):
    """What to do: one coding task."""

    id: str = Field(description="Task id, a UUIDv7 string (codefactory.core.ids.new_id).")
    prompt: str = Field(min_length=1, description="The user's request, in their words.")
    repo: RepoSourceSpec = Field(description="Where the repository comes from.")
    profile: str = Field(default="default", min_length=1, description="Name of the agent profile in profiles/.")
    limits: LimitOverrides = Field(
        default_factory=LimitOverrides, description="Per-task overrides of the profile's limits."
    )
    checks: list[str] = Field(
        default_factory=list, description="Shell commands run in the repository after the agent finishes."
    )
    hidden_checks_dir: str | None = Field(
        default=None,
        description=f"Absolute local directory copied into <workdir>/{HIDDEN_CHECKS_DIRNAME}/ after the diff is taken "
        "and before the checks run, so the agent never sees it. Used by the benchmark's hidden checks.",
    )
    delivery: Delivery = Field(default_factory=Delivery, description="What happens to a successful change (1.3.0).")
    expect: Literal["changes", "answer"] = Field(
        default="changes",
        description="changes: the task must change the repository. answer: a question about the code (explain, "
        "summarize, review); the agent must not edit, its final message is the result, nothing is delivered (1.4.0).",
    )
    resume_from: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description="Id of an earlier attempt at this task that stopped early: its saved work is applied to the "
        "repository before the agent starts, and the agent continues from it (1.6.0).",
    )
    runs_on: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9-]{1,64}$",
        description="Id of the user's machine that runs this task (1.10.0, D-44). None: Code Factory's own workers.",
    )

    @model_validator(mode="after")
    def _delivery_needs_github(self) -> TaskSpec:
        if self.delivery.mode != "none" and self.repo.kind != "github":
            raise ValueError("delivery.mode other than 'none' needs a GitHub repository source")
        if self.expect == "answer" and self.delivery.mode != "none":
            raise ValueError("an answer task delivers nothing: delivery.mode must be 'none'")
        if self.resume_from is not None and self.expect == "answer":
            raise ValueError("a question is asked again, not resumed: resume_from needs expect='changes'")
        return self


# ---------------------------------------------------------------------------------------------------------------
# Agent profiles
# ---------------------------------------------------------------------------------------------------------------

AgentTool = Literal["terminal", "file_editor", "task_tracker"]


class ModelRef(_Input):
    """Which model the agent uses and where its credentials come from. Secrets are referenced, never written."""

    model: str = Field(min_length=1, description="The model name as Vizhi names it.")
    base_url_env: str = Field(
        default="CF_VIZHI_BASE_URL",
        pattern=r"^CF_[A-Z0-9_]+$",
        description="Environment variable holding the API base URL. Must start with CF_ (1.2.0).",
    )
    api_key_env: str = Field(
        default="CF_VIZHI_API_KEY",
        pattern=r"^CF_[A-Z0-9_]+$",
        description="Environment variable holding the API key. Must start with CF_, so a profile cannot send any "
        "other secret in the environment (for example AWS_SECRET_ACCESS_KEY) to a model endpoint (1.2.0).",
    )
    temperature: float | None = Field(
        default=None, ge=0, le=2, description="Sampling temperature; None uses the default."
    )
    max_output_tokens: int | None = Field(
        default=None, ge=1, description="Output token cap per call; None uses the default."
    )
    input_cost_per_mtok: float | None = Field(
        default=None,
        ge=0,
        description="USD per million input tokens. LiteLLM does not know Vizhi's model names, so without prices cost "
        "reads as 0 and max_budget_usd can never trigger. None means unknown.",
    )
    output_cost_per_mtok: float | None = Field(
        default=None, ge=0, description="USD per million output tokens. None means unknown."
    )
    vision: bool = Field(
        default=False,
        description="The model reads images (1.8.0): screenshots the agent takes of the UI it builds (cf-preview) "
        "reach it. Off for models that only read text; LiteLLM does not know the gateway's model names.",
    )


class NativeAgent(_Input):
    """A coding CLI that is the whole agent, with its own tools, run inside the task's sandbox (``engine: native``,
    D-42). It signs in with this machine's CLI login, copied into the sandbox for the run and deleted after it."""

    cli: Literal["codex", "claude"] = Field(
        description="Which CLI: codex (OpenAI's Codex CLI) or claude (Claude Code, D-104: it signs in through a "
        "pass-through on a user's own computer, and no credential goes into the sandbox)."
    )
    effort: Literal["minimal", "low", "medium", "high", "xhigh", "max"] | None = Field(
        default=None, description="Reasoning effort; None keeps the CLI's default."
    )


class AgentProfile(_Input):
    """How the agent is configured. Loaded from profiles/<name>.yaml."""

    name: str = Field(min_length=1, description="Profile name; matches the file name.")
    label: str = Field(
        default="", max_length=100, description="What users see for this profile (Superfill's settings); else its name."
    )
    model: ModelRef = Field(description="The model and its credentials.")
    tools: list[AgentTool] = Field(
        default_factory=lambda: ["terminal", "file_editor", "task_tracker"],
        description="Tools the agent may use. The browser is never enabled in step 1.",
    )
    condenser: bool = Field(default=True, description="Whether the agent condenses long histories.")
    system_prompt: Literal["full", "compact"] = Field(
        default="full",
        description="full: the beats SDK's system prompt. compact: Code Factory's own, an eighth of the size. The "
        "prompt is sent again on every step, so it is a large part of a small task's tokens (1.13.0, D-100).",
    )
    prompt_additions: str = Field(default="", description="Text appended to the task framing prompt.")
    limits: Limits = Field(default_factory=Limits, description="Default limits; a task may override single fields.")
    engine: Literal["beats", "native"] = Field(
        default="beats",
        description="beats: Code Factory's agent (the beats SDK) drives the model; native: the CLI in ``native`` is "
        "the agent, with its own tools, inside the sandbox (D-42). ``model.model`` is then the CLI's model name.",
    )
    native: NativeAgent | None = Field(default=None, description="The CLI, for ``engine: native``.")

    @model_validator(mode="after")
    def _native_needs_its_cli(self) -> AgentProfile:
        if (self.engine == "native") != (self.native is not None):
            raise ValueError("engine: native needs a native section, and a native section needs engine: native")
        return self


# ---------------------------------------------------------------------------------------------------------------
# Sandboxes
# ---------------------------------------------------------------------------------------------------------------


class NetworkPolicy(_Input):
    """Outbound network rules for a sandbox (step 5: ``allowlist``)."""

    mode: Literal["open", "allowlist"] = Field(
        default="open", description="open: unrestricted; allowlist: only ``allow`` hosts, through the egress proxy."
    )
    allow: list[str] = Field(
        default_factory=list,
        description='Host names (exact, or "*.example.com" for subdomains) reachable in allowlist mode: ports 80 and '
        "443 on public addresses; ``host:port`` for another port or a private address.",
    )
    private: Literal["blocked", "open"] = Field(
        default="blocked",
        description="open mode: whether the sandbox may reach private addresses (1.10.0, D-45): its host, the network "
        "the host is in, a cloud's metadata service. blocked: only ``private_allow``.",
    )
    private_allow: list[str] = Field(
        default_factory=list, description="host:port pairs on private addresses it may reach (its model endpoint)."
    )
    block: list[str] = Field(
        default_factory=list, description="Further addresses or networks refused when private is blocked."
    )


class SandboxSpec(_Input):
    """What sandbox to create."""

    image: str = Field(min_length=1, description="Container image, e.g. codefactory-sandbox:local.")
    cpus: float = Field(default=2.0, gt=0, description="CPU limit in cores.")
    memory_mb: int = Field(default=4096, ge=256, description="Memory limit in MiB; swap is disabled.")
    pids_limit: int = Field(default=1024, ge=64, description="Maximum number of processes.")
    disk_mb: int = Field(
        default=20480,
        ge=64,
        description="Disk the sandbox may write, in MiB, with the package cache it uses. One over it is removed.",
    )
    network: NetworkPolicy = Field(default_factory=NetworkPolicy, description="Outbound network rules.")
    env: dict[str, str] = Field(default_factory=dict, description="Environment variables. Non-secret values only.")
    labels: dict[str, str] = Field(default_factory=dict, description="Extra container labels.")
    ttl_seconds: int = Field(default=3600, ge=60, description="After this the reaper may destroy the sandbox.")
    cache_volume: str | None = Field(
        default=None,
        pattern=r"^cf-cache-[0-9a-f]{16}$",
        description="A volume of package downloads (npm, pnpm, yarn, pip) kept between one user's sandboxes, mounted "
        "at /opt/cf-cache, so installs do not start from nothing every task (1.9.0). One per user: never shared.",
    )


class SandboxHandle(_Value):
    """How to reach a sandbox that exists."""

    id: str = Field(description="Provider-specific sandbox id (the container id for Docker).")
    provider: str = Field(description='Which provider created it, e.g. "docker".')
    url: str = Field(description="Base URL of the agent-server inside the sandbox.")
    session_key: SecretStr = Field(description="The agent-server's SESSION_API_KEY. Never log or store it.")
    created_at: AwareDatetime = Field(description="When the sandbox was created.")
    expires_at: AwareDatetime = Field(description="When the reaper may destroy it.")
    root: str = Field(
        default="/workspace",
        description="The sandbox's work folder (1.10.0): the repository is <root>/project. A container's is always "
        "/workspace; a machine running tasks directly on itself has one folder per task.",
    )


# ---------------------------------------------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------------------------------------------


class TaskEventKind(StrEnum):
    """What kind of thing happened. Consumers must ignore kinds they do not know."""

    status = "status"
    agent_message = "agent_message"
    plan = "plan"
    command = "command"
    command_output = "command_output"
    file_edit = "file_edit"
    check = "check"
    error = "error"
    metric = "metric"
    other = "other"


class TaskEvent(_Value):
    """One thing that happened during a task, in Code Factory's own vocabulary (D-4)."""

    task_id: str = Field(description="The task this event belongs to.")
    seq: int = Field(ge=1, description="1, 2, 3… per task with no gaps. Assigned by the runner.")
    at: AwareDatetime = Field(description="When it happened.")
    kind: TaskEventKind = Field(description="What kind of thing happened.")
    summary: str = Field(description=f"One line, at most {SUMMARY_MAX_CHARS} characters, safe to show a user.")
    data: dict[str, Any] = Field(
        default_factory=dict, description="Small and redacted details. Full detail lives in artifacts."
    )

    @field_validator("summary", mode="before")
    @classmethod
    def _one_short_line(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        line = " ".join(value.split())
        if len(line) > SUMMARY_MAX_CHARS:
            line = line[: SUMMARY_MAX_CHARS - 1] + "…"
        return line


# ---------------------------------------------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------------------------------------------


class TaskStatus(StrEnum):
    """Where a task is in its lifecycle (ARCHITECTURE.md §4).

    A ``RunResult`` (one sandbox run) always ends in a terminal status. ``queued``, ``awaiting_approval`` and
    ``pushing`` belong to the task as a whole (``TaskRecord``), driven by the worker (1.3.0).
    """

    queued = "queued"
    provisioning = "provisioning"
    preparing_repo = "preparing_repo"
    running_agent = "running_agent"
    checking = "checking"
    awaiting_approval = "awaiting_approval"
    pushing = "pushing"
    succeeded = "succeeded"
    failed = "failed"
    cancelled = "cancelled"
    timed_out = "timed_out"
    budget_exceeded = "budget_exceeded"

    @property
    def is_terminal(self) -> bool:
        return self in TERMINAL_STATUSES


TERMINAL_STATUSES: frozenset[TaskStatus] = frozenset(
    {TaskStatus.succeeded, TaskStatus.failed, TaskStatus.cancelled, TaskStatus.timed_out, TaskStatus.budget_exceeded}
)


class ErrorInfo(_Value):
    """Why a task did not succeed."""

    code: str = Field(description="Stable machine-readable code, e.g. checks_failed or docker_unavailable.")
    message: str = Field(description="Safe to show a user.")


class CheckResult(_Value):
    """One check command run after the agent finished."""

    command: str = Field(description="The shell command.")
    exit_code: int | None = Field(description="Exit code; None when it did not finish.")
    duration_s: float = Field(ge=0, description="How long it ran, in seconds.")
    output_tail: str = Field(description="The end of its combined output. The full output is in artifacts.")
    timed_out: bool = Field(default=False, description="Whether it was stopped by its timeout.")

    @property
    def passed(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


KEYS_MAX = 20
"""Places with a key that are named for one change."""


class DiffStats(_Value):
    """Size of the change against the baseline."""

    files_changed: int = Field(ge=0, description="Number of files changed.")
    insertions: int = Field(ge=0, description="Lines added.")
    deletions: int = Field(ge=0, description="Lines removed.")
    files: list[str] = Field(description="Paths of changed files, relative to the repository root.")
    keys: list[str] = Field(
        default_factory=lambda: [],
        max_length=KEYS_MAX,
        description="Where the change seems to hold a key or a password (1.11.0): a path, mostly with a line, like "
        "src/mail.ts:12. The value itself is nowhere in the task.",
    )
    keys_unsearched: bool = Field(
        default=False,
        description="True when the change, or a part of it, could not be searched for keys (1.11.0): ``keys`` may not "
        "be all of them.",
    )


class RunMetrics(_Value):
    """Time, effort and cost of one run. None means the value was not reported; never an estimate."""

    duration_s: float = Field(ge=0, description="Whole run, provisioning to cleanup, in seconds.")
    agent_duration_s: float = Field(ge=0, description="Time the agent ran, in seconds.")
    iterations: Count | None = Field(description="Agent steps taken.")
    prompt_tokens: Count | None = Field(description="Input tokens across all model calls.")
    completion_tokens: Count | None = Field(description="Output tokens across all model calls.")
    cost_usd: float | None = Field(description="Model cost in USD as reported by the agent-server.")
    model: str = Field(description="The model the run used, as Vizhi names it.")


class DeliveryResult(_Value):
    """The change as a commit, and where it went (1.3.0)."""

    branch: str = Field(description="The branch the change is committed on.")
    base_branch: str = Field(description="The branch it starts from.")
    base_sha: str = Field(description="The commit it starts from.")
    commit_sha: str = Field(description="The commit holding the change.")
    bundle_artifact: str = Field(description="Artifact name of the git bundle (base_sha..branch) kept for pushing.")
    pushed: bool = Field(default=False, description="Whether the branch is on GitHub.")
    pr_url: str | None = Field(default=None, description="The pull request, once opened.")
    pr_number: int | None = Field(default=None, description="The pull request number, once opened.")
    updates_existing: bool = Field(
        default=False,
        description="The branch already existed on GitHub when the task started: the change goes on top of it (1.7.0).",
    )
    pr_updated: bool = Field(
        default=False,
        description="The branch already had an open pull request, which now carries the change (no new one was "
        "opened) (1.7.0).",
    )
    rebased_onto: str | None = Field(
        default=None,
        description="The branch moved on GitHub after the task started (someone pushed): the change was replayed on "
        "top of this commit before pushing, so nobody's work was overwritten. commit_sha is the replayed commit "
        "(1.7.0).",
    )


LIVE_TOKEN_PATTERN = r"^[a-z0-9]{24,64}$"  # noqa: S105 - a pattern, not a secret


class LiveApp(_Value):
    """A web app the agent left running in its sandbox for the user to open and use (``cf-live``, 1.9.0), like a
    preview of a pull request, but the very app the agent built and is still serving."""

    port: int = Field(ge=1, le=65535, description="The app's port inside the sandbox, as the agent named it.")
    title: str = Field(min_length=1, max_length=80, description="What the agent called it, e.g. 'Portfolio'.")
    sandbox_id: str = Field(min_length=1, description="The sandbox that serves it; kept running while it is live.")
    upstream_url: str = Field(
        pattern=r"^http://[^/\s]+$",
        description="Where the worker's host reaches the sandbox's live port, e.g. http://127.0.0.1:55012. Only the "
        "live gateway uses it; never shown to the user.",
    )


class LocalApp(_Value):
    """A web app the agent left running on the user's own machine, for a browser on that computer (1.11.0, D-59). The
    machine names it, so it can only ever be an address of the computer that opens it: nothing of Code Factory
    connects to it, and nobody else can."""

    port: int = Field(ge=1, le=65535, description="The app's port inside the sandbox, as the agent named it.")
    title: str = Field(min_length=1, max_length=80, description="What the agent called it, e.g. 'Portfolio'.")
    url: str = Field(
        pattern=r"^http://app-[0-9a-f]{16}\.localhost:[1-9][0-9]{0,4}/$",
        description="A name of its own below localhost, so its cookies are not those of the user's other local apps.",
    )
    ends_at: AwareDatetime = Field(description="When the machine stops it at the latest.")


class LiveState(_Value):
    """A task's live app as the worker keeps it (1.9.0): the link's secret token, the app, and how long it lives. It
    lives ``live_idle_s`` after it was last used (``expires_at`` moves forward on use), never past ``ends_at``."""

    token: str = Field(pattern=LIVE_TOKEN_PATTERN, description="The secret in the link's host name. Lowercase.")
    app: LiveApp = Field(description="The app the link goes to.")
    started_at: AwareDatetime = Field(description="When the link was made.")
    expires_at: AwareDatetime = Field(description="When it stops unless it is used again.")
    ends_at: AwareDatetime = Field(description="When it stops whatever happens.")
    stopped_at: AwareDatetime | None = Field(default=None, description="When its sandbox was removed.")

    def active(self, now: datetime) -> bool:
        return self.stopped_at is None and now < self.expires_at and now < self.ends_at


class RunResult(_Value):
    """The outcome of one task run."""

    task_id: str = Field(description="The task.")
    status: TaskStatus = Field(description="A terminal status.")
    agent_finished: bool = Field(description="The agent said it was done, as opposed to being stopped by a limit.")
    summary: str | None = Field(description="The agent's final message.")
    diff_stats: DiffStats | None = Field(description="Size of the change; None when no diff was taken.")
    checks: list[CheckResult] = Field(description="Check commands in the order they ran.")
    metrics: RunMetrics = Field(description="Time, effort and cost.")
    error: ErrorInfo | None = Field(description="Why it did not succeed; None on success.")
    artifacts_path: str = Field(description="Where the run's artifacts are stored.")
    delivery: DeliveryResult | None = Field(
        default=None, description="The committed change, when the task asked for delivery and the run succeeded."
    )
    previews: list[str] = Field(
        default_factory=lambda: [],
        max_length=PREVIEWS_MAX,
        description="Screenshots of the UI the agent took last (1.8.0), as artifact names under previews/: what the "
        "user sees with the task.",
    )
    live: LiveApp | None = Field(
        default=None,
        description="The web app the agent left running for the user (1.9.0); its sandbox was kept, not destroyed.",
    )
    local_app: LocalApp | None = Field(
        default=None, description="The same on the user's own machine (1.11.0): the machine keeps its sandbox."
    )

    @model_validator(mode="after")
    def _terminal_and_consistent(self) -> RunResult:
        if not self.status.is_terminal:
            raise ValueError(f"RunResult.status must be terminal, got {self.status.value!r}")
        if self.status is TaskStatus.succeeded and self.error is not None:
            raise ValueError("a succeeded RunResult cannot carry an error")
        return self


# ---------------------------------------------------------------------------------------------------------------
# Tasks as a whole (worker, API, Superfill)
# ---------------------------------------------------------------------------------------------------------------


class TaskRecord(_Value):
    """A task across its whole lifecycle: what the API returns and the worker updates (1.3.0)."""

    id: str = Field(description="The task id (TaskSpec.id).")
    owner: str = Field(description="Superfill user id the task belongs to.")
    title: str = Field(description="A short title derived from the prompt, for cards and lists.")
    status: TaskStatus = Field(description="Where the task is.")
    spec: TaskSpec = Field(description="What was asked.")
    created_at: AwareDatetime = Field(description="When the task was created.")
    updated_at: AwareDatetime = Field(description="Last status change.")
    started_at: AwareDatetime | None = Field(default=None, description="When a worker started it.")
    finished_at: AwareDatetime | None = Field(default=None, description="When it reached a terminal status.")
    result: RunResult | None = Field(default=None, description="The sandbox run's outcome, once it finished.")
    delivery: DeliveryResult | None = Field(default=None, description="The committed change and where it went.")
    error: ErrorInfo | None = Field(default=None, description="Why the task did not succeed.")
    cancel_requested: bool = Field(default=False, description="A cancel was asked for and not yet acted on.")
    last_event_seq: int = Field(default=0, ge=0, description="Sequence number of the newest stored TaskEvent.")
    live: LiveState | None = Field(default=None, description="The live app and its link, once there is one (1.9.0).")
    machine_id: str | None = Field(
        default=None,
        description="The user's machine that runs (or will run) it (1.10.0): spec.runs_on, or the machine that took "
        "it with codefactory run --id. None: Code Factory's own workers.",
    )
