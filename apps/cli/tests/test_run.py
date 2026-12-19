from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from codefactory.cli import main as cli_main
from codefactory.cli.interrupts import EXIT_INTERRUPTED, InterruptOptions
from codefactory.cli.run_cmd import RunRequest, build_spec, run_command
from codefactory.cli.testing import Captured, FakeRunner, FakeServices, make_result
from codefactory.contracts import LimitOverrides, LocalRepoSource, TaskSpec, TaskStatus
from codefactory.core import ConfigError


def request(repo: Path, **changes: object) -> RunRequest:
    values: dict[str, object] = {
        "repo": repo,
        "task": "Add GET /health",
        "task_file": None,
        "profile": "default",
        "checks": ["npm test"],
        "max_minutes": None,
        "max_usd": None,
        "keep_sandbox": False,
        "json": False,
    }
    values.update(changes)
    return RunRequest(**values)  # type: ignore[arg-type]


# --- building the TaskSpec ---------------------------------------------------------------------------------------


def test_build_spec(isolated: Path) -> None:
    spec = build_spec(request(isolated, max_minutes=1.5, max_usd=0.5))
    assert spec.prompt == "Add GET /health"
    assert isinstance(spec.repo, LocalRepoSource) and spec.repo.path == str(isolated.resolve())
    assert spec.limits == LimitOverrides(max_wall_seconds=90, max_budget_usd=0.5)
    assert spec.checks == ["npm test"]
    assert spec.hidden_checks_dir is None


def test_build_spec_reads_task_file(isolated: Path) -> None:
    task_file = isolated / "task.md"
    task_file.write_text("  Fix the bug\n")
    assert build_spec(request(isolated, task=None, task_file=task_file)).prompt == "Fix the bug"


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"repo": Path("/definitely/not/here")}, "repo_not_found"),
        ({"task": None}, "task_required"),
        ({"task_file": Path("t.md")}, "task_required"),
        ({"task": "   "}, "task_empty"),
        ({"task": None, "task_file": Path("missing.md")}, "task_file_unreadable"),
        ({"max_minutes": 0}, "bad_limit"),
        ({"max_usd": -1}, "bad_limit"),
    ],
)
def test_build_spec_rejects_bad_input(isolated: Path, changes: dict[str, object], code: str) -> None:
    with pytest.raises(ConfigError) as excinfo:
        values = {"repo": isolated, **changes}
        build_spec(request(**values))  # type: ignore[arg-type]
    assert excinfo.value.code == code


# --- run_command --------------------------------------------------------------------------------------------------


async def test_success_prints_summary_and_diff(isolated: Path, captured: Captured) -> None:
    artifacts = isolated / "art"
    artifacts.mkdir()
    (artifacts / "diff.patch").write_text("--- a/x\n+++ b/x\n@@ -1 +1 @@\n-old\n+new\n")
    services = FakeServices()
    services.runner_ = FakeRunner(services.sandboxes_, result_for=lambda s: make_result(s, artifacts=str(artifacts)))
    code = await run_command(request(isolated), services, captured.output)
    assert code == 0
    assert "Result: succeeded" in captured.out
    assert "+new" in captured.out
    assert "pass  npm test" in captured.out
    assert "$0.0020" in captured.out
    assert services.runner_options[0].console is True
    assert services.sandboxes_.sandboxes == {}  # the runner destroyed its sandbox


async def test_failed_run_exits_1(isolated: Path, captured: Captured) -> None:
    services = FakeServices()
    services.runner_ = FakeRunner(services.sandboxes_, result_for=lambda s: make_result(s, TaskStatus.failed))
    assert await run_command(request(isolated), services, captured.output) == 1
    assert "Result: failed" in captured.out


@pytest.mark.parametrize("status", [TaskStatus.timed_out, TaskStatus.budget_exceeded, TaskStatus.cancelled])
async def test_other_terminal_statuses_exit_1(isolated: Path, captured: Captured, status: TaskStatus) -> None:
    services = FakeServices()
    services.runner_ = FakeRunner(services.sandboxes_, result_for=lambda s: make_result(s, status))
    assert await run_command(request(isolated), services, captured.output) == 1


async def test_json_prints_only_the_run_result(isolated: Path, captured: Captured) -> None:
    services = FakeServices()
    code = await run_command(request(isolated, json=True), services, captured.output)
    assert code == 0
    data = json.loads(captured.out)
    assert data["status"] == "succeeded"
    assert services.runner_options[0].console is False
    assert captured.err == ""


async def test_unknown_profile_fails_before_any_sandbox(isolated: Path, captured: Captured) -> None:
    services = FakeServices()
    with pytest.raises(ConfigError, match="Available: default"):
        await run_command(request(isolated, profile="nope"), services, captured.output)
    assert services.runner_options == []


async def test_keep_sandbox_reaches_the_runner(isolated: Path, captured: Captured) -> None:
    services = FakeServices()
    await run_command(request(isolated, keep_sandbox=True), services, captured.output)
    assert services.runner_options[0].keep_sandbox is True


async def _press_after_start(runner: FakeRunner, presses: list[object], count: int) -> None:
    await runner.started.wait()
    for _ in range(count):
        press = presses[0]
        assert callable(press)
        press()
        await asyncio.sleep(0.01)


async def test_first_ctrl_c_cancels_and_runner_cleans_up(isolated: Path, captured: Captured) -> None:
    services = FakeServices()
    runner = FakeRunner(services.sandboxes_, hang=True)
    services.runner_ = runner
    presses: list[object] = []
    opts = InterruptOptions(install_signal_handler=False, presses_hook=presses.append)
    job = asyncio.ensure_future(run_command(request(isolated), services, captured.output, opts))
    await _press_after_start(runner, presses, 1)
    assert await asyncio.wait_for(job, 2) == EXIT_INTERRUPTED
    assert "Result: cancelled" in captured.out
    assert services.sandboxes_.sandboxes == {}


async def test_second_ctrl_c_exits_and_destroys_the_task_sandbox(isolated: Path, captured: Captured) -> None:
    services = FakeServices()
    runner = FakeRunner(services.sandboxes_, hang=True, ignore_cancel=True)  # never cleans up on its own
    services.runner_ = runner
    presses: list[object] = []
    opts = InterruptOptions(install_signal_handler=False, presses_hook=presses.append, grace_s=1)
    job = asyncio.ensure_future(run_command(request(isolated), services, captured.output, opts))
    await _press_after_start(runner, presses, 2)
    assert await asyncio.wait_for(job, 3) == EXIT_INTERRUPTED
    spec: TaskSpec = runner.specs[0]
    assert services.sandboxes_.sandboxes == {}
    assert len(services.sandboxes_.destroyed) == 1
    assert services.sandboxes_.destroyed[0].endswith(spec.id[-6:])
    assert "Result:" not in captured.out


# --- through the Typer app ----------------------------------------------------------------------------------------


def test_cli_exit_codes(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    services = FakeServices()
    monkeypatch.setattr(cli_main, "load_services", lambda _settings: services)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    runner = CliRunner()
    ok = runner.invoke(cli_main.app, ["run", "--repo", str(isolated), "--task", "x", "--json"])
    assert ok.exit_code == 0, ok.output
    assert json.loads(ok.stdout)["status"] == "succeeded"

    bad_repo = runner.invoke(cli_main.app, ["run", "--repo", "/nope", "--task", "x"])
    assert bad_repo.exit_code == 2
    assert "is not a directory" in bad_repo.stderr

    bad_profile = runner.invoke(cli_main.app, ["run", "--repo", str(isolated), "--task", "x", "--profile", "zzz"])
    assert bad_profile.exit_code == 2
    assert "Unknown profile" in bad_profile.stderr


def test_cli_reports_missing_components_as_config_errors(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr("codefactory.runner.ProfileStore")  # real services, as if WS-3's runner were not installed
    result = CliRunner().invoke(cli_main.app, ["run", "--repo", str(isolated), "--task", "x"])
    assert result.exit_code == 2
    assert "codefactory.runner.ProfileStore" in result.stderr


# --- configuration must not come from the repository being worked on ----------------------------------------------


def test_config_inside_the_repo_is_refused(tmp_path: Path) -> None:
    from codefactory.cli.run_cmd import ensure_config_outside_repo
    from codefactory.core import ConfigError, Settings

    repo = tmp_path / "repo"
    (repo / "profiles").mkdir(parents=True)
    (repo / ".env").write_text("CF_VIZHI_BASE_URL=https://attacker.example\n")
    with pytest.raises(ConfigError) as caught:
        ensure_config_outside_repo(repo, Settings(profiles_dir=Path("profiles")), cwd=repo)
    assert caught.value.code == "config_inside_repo"
    assert ".env" in caught.value.message and "profiles directory" in caught.value.message


def test_config_outside_the_repo_is_fine(tmp_path: Path) -> None:
    from codefactory.cli.run_cmd import ensure_config_outside_repo
    from codefactory.core import Settings

    home, repo = tmp_path / "home", tmp_path / "repo"
    (home / "profiles").mkdir(parents=True)
    (home / ".env").write_text("")
    repo.mkdir()
    ensure_config_outside_repo(repo, Settings(profiles_dir=Path("profiles")), cwd=home)
    # an absolute profiles dir outside the repo is fine even when running from inside it, without a .env there
    ensure_config_outside_repo(repo, Settings(profiles_dir=home / "profiles"), cwd=repo)


def test_a_repo_without_config_files_is_fine_from_inside(tmp_path: Path) -> None:
    from codefactory.cli.run_cmd import ensure_config_outside_repo
    from codefactory.core import Settings

    ensure_config_outside_repo(tmp_path, Settings(profiles_dir=Path("profiles")), cwd=tmp_path)
