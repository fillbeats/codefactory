"""``cf eval``: run the benchmark and write a results table (brief §5).

Task files are WS-2's format (``evals/tasks/*.yaml``, checked by ``evals/verify.py``). A task that expects
``changes`` succeeds when the run succeeds. A task that expects an ``explanation`` (an ambiguous request) succeeds
when the agent finished without changing anything and every check passed.
"""

from __future__ import annotations

import asyncio
import math
import statistics
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from codefactory.cli.interrupts import EXIT_INTERRUPTED, InterruptOptions, supervise
from codefactory.cli.output import Output
from codefactory.cli.ports import Runner, RunnerOptions, Services
from codefactory.cli.run_cmd import destroy_task_sandboxes
from codefactory.contracts import AgentProfile, LimitOverrides, LocalRepoSource, RunResult, TaskSpec, TaskStatus
from codefactory.core import ConfigError, get_logger, new_id

log = get_logger("codefactory.cli.eval")


class EvalTask(BaseModel):
    """One benchmark task file."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$")
    fixture: str
    kind: Literal["feature", "bugfix", "refactor", "ui", "multi_file", "ambiguous"]
    expect: Literal["changes", "explanation"]
    max_minutes: float = Field(gt=0)
    prompt: str = Field(min_length=1)
    checks: list[str]
    notes: str | None = None


@dataclass(frozen=True, slots=True)
class LoadedTask:
    task: EvalTask
    fixture_dir: Path
    hidden_dir: Path | None


@dataclass(frozen=True, slots=True)
class EvalRun:
    task: EvalTask
    repeat: int
    result: RunResult | None
    error: str | None = None

    @property
    def success(self) -> bool:
        return self.result is not None and is_success(self.task, self.result)


def is_success(task: EvalTask, result: RunResult) -> bool:
    if task.expect == "changes":
        return result.status is TaskStatus.succeeded
    no_changes = result.diff_stats is None or result.diff_stats.files_changed == 0
    return result.agent_finished and no_changes and all(check.passed for check in result.checks)


def load_tasks(evals_dir: Path, only: Sequence[str] = ()) -> list[LoadedTask]:
    tasks_dir = evals_dir / "tasks"
    files = sorted(tasks_dir.glob("*.yaml"))
    if not files:
        raise ConfigError("no_eval_tasks", f"No task files in {tasks_dir}.")
    loaded: list[LoadedTask] = []
    for path in files:
        try:
            task = EvalTask.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
        except (OSError, yaml.YAMLError, ValidationError) as error:
            raise ConfigError("bad_eval_task", f"{path.name} is not a valid task file: {error}") from error
        if task.id != path.stem:
            raise ConfigError("bad_eval_task", f"{path.name}: id {task.id!r} must match the file name.")
        fixture_dir = (evals_dir / "fixtures" / task.fixture).resolve()
        if not fixture_dir.is_dir():
            raise ConfigError("bad_eval_task", f"{path.name}: fixture {task.fixture!r} not found.")
        hidden = (evals_dir / "hidden" / task.id).resolve()
        loaded.append(LoadedTask(task, fixture_dir, hidden if hidden.is_dir() else None))
    if only:
        unknown = sorted(set(only) - {item.task.id for item in loaded})
        if unknown:
            raise ConfigError("unknown_eval_task", f"Unknown task id(s): {', '.join(unknown)}.")
        loaded = [item for item in loaded if item.task.id in only]
    return loaded


def spec_for(item: LoadedTask, profile: str) -> TaskSpec:
    return TaskSpec(
        id=new_id(),
        prompt=item.task.prompt.strip(),
        repo=LocalRepoSource(path=str(item.fixture_dir)),
        profile=profile,
        limits=LimitOverrides(max_wall_seconds=round(item.task.max_minutes * 60)),
        checks=item.task.checks,
        hidden_checks_dir=str(item.hidden_dir) if item.hidden_dir else None,
    )


async def run_all(
    runner: Runner,
    items: Sequence[LoadedTask],
    *,
    profile: str,
    repeat: int,
    parallel: int,
    cancel: asyncio.Event,
    started: set[str],
    on_done: Callable[[EvalRun], None],
) -> list[EvalRun]:
    """Run every task ``repeat`` times, at most ``parallel`` at once. After ``cancel`` is set no new run starts."""
    semaphore = asyncio.Semaphore(parallel)
    jobs = [(item, r) for r in range(1, repeat + 1) for item in items]

    async def one(item: LoadedTask, r: int) -> EvalRun | None:
        async with semaphore:
            if cancel.is_set():
                return None
            spec = spec_for(item, profile)
            started.add(spec.id)
            try:
                run = EvalRun(item.task, r, await runner.run(spec, cancel=cancel))
            except Exception as error:  # one broken run must not stop the benchmark
                log.warning("eval run failed", task=item.task.id, repeat=r, error=str(error))
                run = EvalRun(item.task, r, None, error=str(error)[:200])
            on_done(run)
            return run

    results = await asyncio.gather(*(one(item, r) for item, r in jobs))
    return [run for run in results if run is not None]


# --- results ------------------------------------------------------------------------------------------------------


def percentile(values: Sequence[float], pct: float) -> float | None:
    """Nearest-rank percentile; None for no values."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(pct / 100 * len(ordered)) - 1)]


def results_path(results_dir: Path, profile: str, today: date) -> Path:
    base = results_dir / f"{today.isoformat()}-{profile}.md"
    n = 2
    path = base
    while path.exists():
        path = base.with_name(f"{base.stem}-{n}.md")
        n += 1
    return path


def _fmt_money(value: float | None) -> str:
    return f"${value:.4f}" if value is not None else "–"


def _fmt_seconds(value: float | None) -> str:
    return f"{value:.0f}s" if value is not None else "–"


def render_results(
    runs: Sequence[EvalRun], *, profile: AgentProfile, repeat: int, today: date, interrupted: bool
) -> str:
    rows: list[str] = []
    for run in sorted(runs, key=lambda r: (r.task.id, r.repeat)):
        result = run.result
        if result is None:
            rows.append(f"| {run.task.id} | {run.repeat} | error | – | – | – | – | – | – | {run.error or ''} |")
            continue
        m = result.metrics
        passed = sum(check.passed for check in result.checks)
        tokens = (
            f"{m.prompt_tokens + m.completion_tokens:,}"
            if m.prompt_tokens is not None and m.completion_tokens is not None
            else "–"
        )
        note = result.error.code if result.error else ""
        rows.append(
            f"| {run.task.id} | {run.repeat} | {'yes' if run.success else 'no'} | {result.status.value} "
            f"| {passed}/{len(result.checks)} | {_fmt_seconds(m.duration_s)} | {m.iterations or '–'} | {tokens} "
            f"| {_fmt_money(m.cost_usd)} | {note} |"
        )

    finished = [run.result for run in runs if run.result is not None]
    durations = [r.metrics.duration_s for r in finished]
    costs = [r.metrics.cost_usd for r in finished if r.metrics.cost_usd is not None]
    successes = sum(run.success for run in runs)
    rate = f"{successes}/{len(runs)} ({successes / len(runs):.0%})" if runs else "0/0"
    ref = profile.model
    prices = (
        f"${ref.input_cost_per_mtok}/${ref.output_cost_per_mtok} per Mtok"
        if ref.input_cost_per_mtok is not None and ref.output_cost_per_mtok is not None
        else "no prices in profile: cost is what the endpoint reports, $0 if it reports none"
    )
    lines = [
        f"# Eval results: {profile.name}, {today.isoformat()}",
        "",
        f"- Model: `{ref.model}` ({prices})",
        f"- Limits: {profile.limits.max_iterations} steps, "
        f"{_fmt_money(profile.limits.max_budget_usd) if profile.limits.max_budget_usd else 'no budget'}, "
        "per-task time from the task file",
        f"- Repeats: {repeat}" + (" · **interrupted, partial results**" if interrupted else ""),
        "",
        "| Task | Run | Success | Status | Checks | Time | Steps | Tokens | Cost | Note |",
        "|---|---|---|---|---|---|---|---|---|---|",
        *rows,
        "",
        "## Totals",
        "",
        f"- Success rate: {rate}",
        f"- Median time: {_fmt_seconds(statistics.median(durations) if durations else None)}",
        f"- p90 time: {_fmt_seconds(percentile(durations, 90))}",
        f"- Median cost: {_fmt_money(statistics.median(costs) if costs else None)}",
        "",
    ]
    return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class EvalRequest:
    evals_dir: Path
    profile: str
    only: list[str]
    parallel: int
    repeat: int


async def eval_command(
    request: EvalRequest,
    services: Services,
    out: Output,
    *,
    today: date | None = None,
    interrupts: InterruptOptions | None = None,
) -> int:
    if request.parallel < 1 or request.repeat < 1:
        raise ConfigError("bad_option", "--parallel and --repeat must be at least 1.")
    items = load_tasks(request.evals_dir, request.only)
    profile = services.profiles().get(request.profile)
    runner = services.runner(RunnerOptions(console=False))
    total = len(items) * request.repeat
    out.notice(f"Running {total} run(s): {len(items)} task(s) × {request.repeat}, {request.parallel} at a time")
    started: set[str] = set()
    completed: list[EvalRun] = []

    def on_done(run: EvalRun) -> None:
        completed.append(run)
        done_count = len(completed)
        status = run.result.status.value if run.result else "error"
        mark = out.style("ok  ", "green") if run.success else out.style("miss", "red")
        out.notice(f"[{done_count}/{total}] {mark} {run.task.id} #{run.repeat} ({status})")

    supervised = await supervise(
        lambda cancel: run_all(
            runner,
            items,
            profile=request.profile,
            repeat=request.repeat,
            parallel=request.parallel,
            cancel=cancel,
            started=started,
            on_done=on_done,
        ),
        cleanup=destroy_task_sandboxes(services.sandboxes, lambda: set(started)),
        out=out,
        options=interrupts,
    )
    runs = completed  # also holds the runs that finished before a second Ctrl-C abandoned the rest
    day = today or date.today()
    path = results_path(request.evals_dir / "results", request.profile, day)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        render_results(runs, profile=profile, repeat=request.repeat, today=day, interrupted=supervised.interrupted),
        encoding="utf-8",
    )
    successes = sum(run.success for run in runs)
    out.line(f"{successes}/{len(runs)} succeeded · results: {path}")
    return EXIT_INTERRUPTED if supervised.interrupted else 0
