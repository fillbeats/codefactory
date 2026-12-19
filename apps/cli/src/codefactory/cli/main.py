"""The ``cf`` command (brief §4.7). Commands parse options, then hand off to the modules beside this one."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import Annotated, Any

import typer

from codefactory.cli.doctor import DoctorContext, print_doctor, run_doctor
from codefactory.cli.evals import EvalRequest, eval_command
from codefactory.cli.interrupts import EXIT_INTERRUPTED
from codefactory.cli.output import Output
from codefactory.cli.ports import Services
from codefactory.cli.run_cmd import EXIT_CONFIG, EXIT_FAILED, RunRequest, ensure_config_outside_repo, run_command
from codefactory.cli.secrets_cmd import secrets_app
from codefactory.cli.services import load_services
from codefactory.core import CodeFactoryError, ConfigError, Settings, configure_logging, get_logger

app = typer.Typer(
    name="cf",
    help="Code Factory: run a coding agent on a repository in an isolated sandbox.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_enable=False,
)
sandbox_app = typer.Typer(help="Manage Code Factory sandbox containers (found by label only).", no_args_is_help=True)
app.add_typer(sandbox_app, name="sandbox")
app.add_typer(secrets_app, name="secrets")

log = get_logger("codefactory.cli")


def _show_version(value: bool) -> None:
    if value:
        typer.echo(f"cf {version('codefactory-cli')}")
        raise typer.Exit


@app.callback()
def main(
    _version: Annotated[
        bool,
        typer.Option("--version", callback=_show_version, is_eager=True, help="Show the version and exit."),
    ] = False,
) -> None:
    """Code Factory command line."""


def _execute(body: Callable[[Settings, Services, Output], Coroutine[Any, Any, int]]) -> None:
    """Common frame for every command: settings, logging, services, error-to-exit-code mapping."""
    out = Output()
    try:
        settings = Settings()
        configure_logging(settings)
        code = asyncio.run(body(settings, load_services(settings), out))
    except ConfigError as error:
        out.error(error.message)
        code = EXIT_CONFIG
    except CodeFactoryError as error:
        out.error(error.message)
        code = EXIT_FAILED
    except KeyboardInterrupt:  # Ctrl-C before the command's own handler was installed
        out.notice("Interrupted.")
        code = EXIT_INTERRUPTED
    except ValueError as error:  # invalid settings from the environment
        out.error(f"Invalid configuration: {error}")
        code = EXIT_CONFIG
    raise typer.Exit(code)


@app.command()
def run(
    repo: Annotated[Path, typer.Option("--repo", help="Path to the repository to work on.")],
    task: Annotated[str | None, typer.Option("--task", help="The coding task, in your own words.")] = None,
    task_file: Annotated[Path | None, typer.Option("--task-file", help="Read the task from a file.")] = None,
    profile: Annotated[str, typer.Option("--profile", help="Agent profile from profiles/.")] = "default",
    check: Annotated[
        list[str] | None, typer.Option("--check", help="Command that must pass after the agent finishes. Repeatable.")
    ] = None,
    max_minutes: Annotated[float | None, typer.Option("--max-minutes", help="Wall-clock limit for the agent.")] = None,
    max_usd: Annotated[float | None, typer.Option("--max-usd", help="Cost ceiling in USD.")] = None,
    keep_sandbox: Annotated[
        bool, typer.Option("--keep-sandbox", help="Debug only: leave the sandbox running afterwards.")
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Print only the RunResult as JSON.")] = False,
) -> None:
    """Run one coding task end to end. Exit 0 succeeded, 1 failed, 2 configuration error, 130 Ctrl-C."""
    request = RunRequest(
        repo=repo,
        task=task,
        task_file=task_file,
        profile=profile,
        checks=list(check or []),
        max_minutes=max_minutes,
        max_usd=max_usd,
        keep_sandbox=keep_sandbox,
        json=json_output,
    )

    def body(settings: Settings, services: Services, out: Output) -> Coroutine[Any, Any, int]:
        ensure_config_outside_repo(request.repo, settings)
        return run_command(request, services, out)

    _execute(body)


@app.command(name="eval")
def eval_(
    profile: Annotated[str, typer.Option("--profile", help="Agent profile to evaluate.")] = "default",
    only: Annotated[list[str] | None, typer.Option("--only", help="Run only this task id. Repeatable.")] = None,
    parallel: Annotated[int, typer.Option("--parallel", help="Runs at the same time.")] = 1,
    repeat: Annotated[int, typer.Option("--repeat", help="Runs per task. Agents are not deterministic.")] = 1,
    evals_dir: Annotated[Path, typer.Option("--evals-dir", help="The benchmark directory.")] = Path("evals"),
) -> None:
    """Run the benchmark and write evals/results/<date>-<profile>.md."""
    request = EvalRequest(evals_dir=evals_dir, profile=profile, only=list(only or []), parallel=parallel, repeat=repeat)
    _execute(lambda _settings, services, out: eval_command(request, services, out))


@app.command()
def doctor(
    profile: Annotated[str, typer.Option("--profile", help="Profile whose model to check.")] = "default",
) -> None:
    """Check Docker, the sandbox image, the profile and the model, with a fix hint for each failure."""

    async def body(settings: Settings, services: Services, out: Output) -> int:
        return print_doctor(await run_doctor(DoctorContext(settings, services, profile)), out)

    _execute(body)


@app.command()
def profiles() -> None:
    """List agent profiles with their model, prices and limits."""

    async def body(_settings: Settings, services: Services, out: Output) -> int:
        rows: list[list[str]] = []
        for item in services.profiles().list():
            ref, limits = item.model, item.limits
            prices = (
                f"{ref.input_cost_per_mtok}/{ref.output_cost_per_mtok}"
                if ref.input_cost_per_mtok is not None and ref.output_cost_per_mtok is not None
                else "–"
            )
            budget = f"${limits.max_budget_usd:g}" if limits.max_budget_usd is not None else "none"
            minutes = f"{limits.max_wall_seconds / 60:g}"
            rows.append([item.name, ref.model, prices, str(limits.max_iterations), budget, minutes])
        if not rows:
            out.line("No profiles found.")
            return 0
        out.table(["PROFILE", "MODEL", "$/MTOK IN/OUT", "STEPS", "BUDGET", "MINUTES"], rows)
        return 0

    _execute(body)


@sandbox_app.command("ls")
def sandbox_ls(
    owner: Annotated[str | None, typer.Option("--owner", help="Only sandboxes of this owner.")] = None,
) -> None:
    """List Code Factory sandboxes."""

    async def body(_settings: Settings, services: Services, out: Output) -> int:
        records = await services.sandboxes().list(owner=owner)
        if not records:
            out.line("No Code Factory sandboxes.")
            return 0
        now = datetime.now(UTC)
        rows = [
            [
                r.id[:12],
                r.status,
                r.task_id or "–",
                r.owner or "–",
                _expiry(r.expires_at, now),
            ]
            for r in records
        ]
        out.table(["SANDBOX", "STATUS", "TASK", "OWNER", "EXPIRES"], rows)
        return 0

    _execute(body)


def _expiry(expires_at: datetime | None, now: datetime) -> str:
    if expires_at is None:
        return "–"
    minutes = round((expires_at - now).total_seconds() / 60)
    return f"in {minutes} min" if minutes >= 0 else f"expired {-minutes} min ago"


@sandbox_app.command("rm")
def sandbox_rm(
    sandbox_ids: Annotated[list[str] | None, typer.Argument(help="Sandbox ids (or unique prefixes).")] = None,
    expired: Annotated[bool, typer.Option("--expired", help="Remove sandboxes past their expiry time.")] = False,
    all_: Annotated[bool, typer.Option("--all", help="Remove every Code Factory sandbox.")] = False,
) -> None:
    """Remove sandboxes by id, every expired one, or all of them."""

    async def body(_settings: Settings, services: Services, out: Output) -> int:
        ids = list(sandbox_ids or [])
        if sum((bool(ids), expired, all_)) != 1:
            raise ConfigError("bad_option", "Give sandbox ids, --expired or --all (exactly one of them).")
        admin = services.sandboxes()
        records = await admin.list()
        if all_:
            targets = [r.id for r in records]
        elif expired:
            now = datetime.now(UTC)
            targets = [r.id for r in records if r.expires_at is not None and r.expires_at <= now]
        else:
            targets: list[str] = []
            for wanted in ids:
                matches = [r.id for r in records if r.id.startswith(wanted)]
                if len(matches) > 1:
                    raise ConfigError("ambiguous_id", f"{wanted!r} matches {len(matches)} sandboxes; give more of it.")
                if not matches:
                    out.notice(f"{wanted}: no such Code Factory sandbox (already gone?)")
                targets += matches
        for sandbox_id in targets:
            await admin.destroy(sandbox_id)
            out.line(f"removed {sandbox_id[:12]}")
        if not targets and (all_ or expired):
            out.line("Nothing to remove.")
        return 0

    _execute(body)
