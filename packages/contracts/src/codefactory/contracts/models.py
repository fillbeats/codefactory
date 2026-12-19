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

from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

CONTRACT_VERSION = "1.2.0"
"""Semantic version of these contracts. Bump the major part on any change that is not additive."""

SUMMARY_MAX_CHARS = 300

HIDDEN_CHECKS_DIRNAME = ".cf-hidden"
"""Directory inside the workdir where ``TaskSpec.hidden_checks_dir`` is staged for the check stage."""


class _Input(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class _Value(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")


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


RepoSourceSpec = Annotated[LocalRepoSource, Field(discriminator="kind")]
"""Where the repository comes from. A GitHub variant is added in step 2; JSON input must always carry ``kind``."""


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


class AgentProfile(_Input):
    """How the agent is configured. Loaded from profiles/<name>.yaml."""

    name: str = Field(min_length=1, description="Profile name; matches the file name.")
    model: ModelRef = Field(description="The model and its credentials.")
    tools: list[AgentTool] = Field(
        default_factory=lambda: ["terminal", "file_editor", "task_tracker"],
        description="Tools the agent may use. The browser is never enabled in step 1.",
    )
    condenser: bool = Field(default=True, description="Whether the agent condenses long histories.")
    prompt_additions: str = Field(default="", description="Text appended to the task framing prompt.")
    limits: Limits = Field(default_factory=Limits, description="Default limits; a task may override single fields.")


# ---------------------------------------------------------------------------------------------------------------
# Sandboxes
# ---------------------------------------------------------------------------------------------------------------


class NetworkPolicy(_Input):
    """Outbound network rules for a sandbox."""

    mode: Literal["open"] = Field(default="open", description='Only "open" in step 1; "allowlist" arrives in step 5.')


class SandboxSpec(_Input):
    """What sandbox to create."""

    image: str = Field(min_length=1, description="Container image, e.g. codefactory-sandbox:local.")
    cpus: float = Field(default=2.0, gt=0, description="CPU limit in cores.")
    memory_mb: int = Field(default=4096, ge=256, description="Memory limit in MiB; swap is disabled.")
    pids_limit: int = Field(default=1024, ge=64, description="Maximum number of processes.")
    network: NetworkPolicy = Field(default_factory=NetworkPolicy, description="Outbound network rules.")
    env: dict[str, str] = Field(default_factory=dict, description="Environment variables. Non-secret values only.")
    labels: dict[str, str] = Field(default_factory=dict, description="Extra container labels.")
    ttl_seconds: int = Field(default=3600, ge=60, description="After this the reaper may destroy the sandbox.")


class SandboxHandle(_Value):
    """How to reach a sandbox that exists."""

    id: str = Field(description="Provider-specific sandbox id (the container id for Docker).")
    provider: str = Field(description='Which provider created it, e.g. "docker".')
    url: str = Field(description="Base URL of the agent-server inside the sandbox.")
    session_key: SecretStr = Field(description="The agent-server's SESSION_API_KEY. Never log or store it.")
    created_at: AwareDatetime = Field(description="When the sandbox was created.")
    expires_at: AwareDatetime = Field(description="When the reaper may destroy it.")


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
    """Where a task is in its lifecycle (ARCHITECTURE.md §4). Step 1 uses the values below."""

    provisioning = "provisioning"
    preparing_repo = "preparing_repo"
    running_agent = "running_agent"
    checking = "checking"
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


class DiffStats(_Value):
    """Size of the change against the baseline."""

    files_changed: int = Field(ge=0, description="Number of files changed.")
    insertions: int = Field(ge=0, description="Lines added.")
    deletions: int = Field(ge=0, description="Lines removed.")
    files: list[str] = Field(description="Paths of changed files, relative to the repository root.")


class RunMetrics(_Value):
    """Time, effort and cost of one run. None means the value was not reported; never an estimate."""

    duration_s: float = Field(ge=0, description="Whole run, provisioning to cleanup, in seconds.")
    agent_duration_s: float = Field(ge=0, description="Time the agent ran, in seconds.")
    iterations: int | None = Field(description="Agent steps taken.")
    prompt_tokens: int | None = Field(description="Input tokens across all model calls.")
    completion_tokens: int | None = Field(description="Output tokens across all model calls.")
    cost_usd: float | None = Field(description="Model cost in USD as reported by the agent-server.")
    model: str = Field(description="The model the run used, as Vizhi names it.")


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

    @model_validator(mode="after")
    def _terminal_and_consistent(self) -> RunResult:
        if not self.status.is_terminal:
            raise ValueError(f"RunResult.status must be terminal, got {self.status.value!r}")
        if self.status is TaskStatus.succeeded and self.error is not None:
            raise ValueError("a succeeded RunResult cannot carry an error")
        return self
