"""``cf run``: one task end to end (brief §1, §4.7)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from codefactory.cli.interrupts import EXIT_INTERRUPTED, InterruptOptions, supervise
from codefactory.cli.output import Output
from codefactory.cli.ports import RunnerOptions, SandboxAdmin, Services
from codefactory.contracts import LimitOverrides, LocalRepoSource, RunResult, TaskSpec, TaskStatus
from codefactory.core import ConfigError, get_logger, new_id

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CONFIG = 2

DIFF_FILE = "diff.patch"

log = get_logger("codefactory.cli.run")


@dataclass(frozen=True, slots=True)
class RunRequest:
    repo: Path
    task: str | None
    task_file: Path | None
    profile: str
    checks: list[str]
    max_minutes: float | None
    max_usd: float | None
    keep_sandbox: bool
    json: bool


def build_spec(request: RunRequest) -> TaskSpec:
    """Validate the command line and turn it into a ``TaskSpec``. Raises ``ConfigError`` on bad input."""
    repo = request.repo.expanduser().resolve()
    if not repo.is_dir():
        raise ConfigError("repo_not_found", f"--repo {request.repo} is not a directory.")
    if (request.task is None) == (request.task_file is None):
        raise ConfigError("task_required", "Give the task with exactly one of --task or --task-file.")
    if request.task_file is not None:
        try:
            prompt = request.task_file.read_text(encoding="utf-8")
        except OSError as error:
            raise ConfigError("task_file_unreadable", f"Cannot read --task-file {request.task_file}.") from error
    else:
        prompt = request.task or ""
    if not prompt.strip():
        raise ConfigError("task_empty", "The task is empty.")
    if request.max_minutes is not None and request.max_minutes <= 0:
        raise ConfigError("bad_limit", "--max-minutes must be greater than 0.")
    if request.max_usd is not None and request.max_usd <= 0:
        raise ConfigError("bad_limit", "--max-usd must be greater than 0.")
    limits = LimitOverrides(
        max_wall_seconds=round(request.max_minutes * 60) if request.max_minutes is not None else None,
        max_budget_usd=request.max_usd,
    )
    return TaskSpec(
        id=new_id(),
        prompt=prompt.strip(),
        repo=LocalRepoSource(path=str(repo)),
        profile=request.profile,
        limits=limits,
        checks=request.checks,
    )


def exit_code_for(result: RunResult | None, *, interrupted: bool) -> int:
    if interrupted:
        return EXIT_INTERRUPTED
    if result is not None and result.status is TaskStatus.succeeded:
        return EXIT_OK
    return EXIT_FAILED


def destroy_task_sandboxes(
    sandboxes: Callable[[], SandboxAdmin], task_ids: Callable[[], set[str]]
) -> Callable[[], Awaitable[None]]:
    """Fallback clean-up for a second Ctrl-C: destroy every sandbox labelled with one of the task ids."""

    async def cleanup() -> None:
        wanted = task_ids()
        if not wanted:
            return
        admin = sandboxes()
        for record in await admin.list():
            if record.task_id in wanted:
                log.info("destroying sandbox after forced exit", sandbox_id=record.id, task_id=record.task_id)
                await admin.destroy(record.id)

    return cleanup


async def run_command(
    request: RunRequest, services: Services, out: Output, interrupts: InterruptOptions | None = None
) -> int:
    spec = build_spec(request)
    services.profiles().get(spec.profile)  # fail fast with the list of profiles, before any sandbox exists
    runner = services.runner(RunnerOptions(console=not request.json, keep_sandbox=request.keep_sandbox))
    if not request.json:
        out.notice(f"Task {spec.id} · profile {spec.profile} · repo {spec.repo.path}")

    supervised = await supervise(
        lambda cancel: runner.run(spec, cancel=cancel),
        cleanup=destroy_task_sandboxes(services.sandboxes, lambda: {spec.id}),
        out=out,
        options=interrupts,
    )
    result = supervised.result
    if result is not None:
        if request.json:
            out.line(result.model_dump_json(indent=2))
        else:
            out.run_result(result, _read_diff(result))
    return exit_code_for(result, interrupted=supervised.interrupted)


def _read_diff(result: RunResult) -> str | None:
    path = Path(result.artifacts_path) / DIFF_FILE
    try:
        return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else None
    except OSError:
        return None
