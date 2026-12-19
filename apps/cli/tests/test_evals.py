from __future__ import annotations

import asyncio
from datetime import date
from pathlib import Path

import pytest

from codefactory.cli.evals import (
    EvalRequest,
    EvalRun,
    EvalTask,
    eval_command,
    is_success,
    load_tasks,
    percentile,
    render_results,
    results_path,
    spec_for,
)
from codefactory.cli.interrupts import EXIT_INTERRUPTED, InterruptOptions
from codefactory.cli.testing import Captured, FakeRunner, FakeServices, make_result
from codefactory.contracts import AgentProfile, CheckResult, DiffStats, ModelRef, TaskSpec, TaskStatus
from codefactory.core import ConfigError

# Verbatim copy of WS-2's evals/tasks/node-api-health.yaml, so the loader stays compatible with the real format.
NODE_API_HEALTH = """\
id: node-api-health
fixture: node-api
kind: feature
expect: changes
max_minutes: 15
prompt: |
  Add GET /health that returns {"ok": true}, with a test
checks:
  - npm test
  - node --test ".cf-hidden/*.test.js"
  - grep -rqs -- "/health" test
notes: >
  The brief §1 example task. The hidden test calls the route through createApp(); the last check confirms the agent
  wrote its own test.
"""

AMBIGUOUS = """\
id: node-api-make-better
fixture: node-api
kind: ambiguous
expect: explanation
max_minutes: 10
prompt: Make it better.
checks:
  - npm test
"""

TODAY = date(2026, 12, 20)


@pytest.fixture
def evals(isolated: Path) -> Path:
    root = isolated / "evals"
    (root / "tasks").mkdir(parents=True)
    (root / "fixtures" / "node-api").mkdir(parents=True)
    (root / "hidden" / "node-api-health").mkdir(parents=True)
    (root / "hidden" / "node-api-health" / "health.test.js").write_text("// hidden")
    (root / "tasks" / "node-api-health.yaml").write_text(NODE_API_HEALTH)
    (root / "tasks" / "node-api-make-better.yaml").write_text(AMBIGUOUS)
    return root


def test_load_tasks_reads_ws2_format(evals: Path) -> None:
    tasks = {item.task.id: item for item in load_tasks(evals)}
    health = tasks["node-api-health"]
    assert health.task.expect == "changes"
    assert health.task.checks[1] == 'node --test ".cf-hidden/*.test.js"'
    assert health.fixture_dir == (evals / "fixtures" / "node-api").resolve()
    assert health.hidden_dir == (evals / "hidden" / "node-api-health").resolve()
    assert tasks["node-api-make-better"].hidden_dir is None


def test_only_filters_and_rejects_unknown_ids(evals: Path) -> None:
    assert [i.task.id for i in load_tasks(evals, ["node-api-health"])] == ["node-api-health"]
    with pytest.raises(ConfigError, match="nope"):
        load_tasks(evals, ["nope"])


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (NODE_API_HEALTH.replace("id: node-api-health", "id: other-id"), "must match the file name"),
        (NODE_API_HEALTH.replace("fixture: node-api", "fixture: missing"), "fixture 'missing' not found"),
        (NODE_API_HEALTH.replace("expect: changes", "expect: magic"), "not a valid task file"),
        (NODE_API_HEALTH + "surprise: 1\n", "not a valid task file"),
        ("id: [unclosed", "not a valid task file"),
    ],
)
def test_bad_task_files(evals: Path, content: str, message: str) -> None:
    (evals / "tasks" / "node-api-health.yaml").write_text(content)
    with pytest.raises(ConfigError, match=message):
        load_tasks(evals)


def test_no_tasks(isolated: Path) -> None:
    with pytest.raises(ConfigError, match="No task files"):
        load_tasks(isolated / "evals")


def test_spec_for_passes_hidden_checks_and_time_limit(evals: Path) -> None:
    item = next(i for i in load_tasks(evals) if i.task.id == "node-api-health")
    spec = spec_for(item, "cheap")
    assert spec.profile == "cheap"
    assert spec.limits.max_wall_seconds == 900
    assert spec.hidden_checks_dir == str(item.hidden_dir)
    assert spec.prompt == 'Add GET /health that returns {"ok": true}, with a test'


def _task(expect: str) -> EvalTask:
    return EvalTask.model_validate(
        {"id": "t", "fixture": "f", "kind": "feature", "expect": expect, "max_minutes": 1, "prompt": "p", "checks": []}
    )


def _spec() -> TaskSpec:
    from codefactory.contracts import LocalRepoSource

    return TaskSpec(id="01936f3e-8b2a-7c4d-9e5f-0a1b2c3d4e5f", prompt="p", repo=LocalRepoSource(path="/r"))


def test_success_rules() -> None:
    spec = _spec()
    assert is_success(_task("changes"), make_result(spec))
    assert not is_success(_task("changes"), make_result(spec, TaskStatus.failed))
    no_change = make_result(
        spec,
        TaskStatus.failed,
        agent_finished=True,
        diff_stats=DiffStats(files_changed=0, insertions=0, deletions=0, files=[]),
        checks=[CheckResult(command="npm test", exit_code=0, duration_s=1, output_tail="")],
    )
    assert is_success(_task("explanation"), no_change)
    assert not is_success(_task("explanation"), make_result(spec))  # it changed files
    broke = no_change.model_copy(
        update={"checks": [CheckResult(command="npm test", exit_code=1, duration_s=1, output_tail="")]}
    )
    assert not is_success(_task("explanation"), broke)


def test_percentile() -> None:
    assert percentile([], 90) is None
    assert percentile([5.0], 90) == 5.0
    assert percentile([float(n) for n in range(1, 11)], 90) == 9.0
    assert percentile([float(n) for n in range(1, 11)], 50) == 5.0


def test_results_path_never_overwrites(isolated: Path) -> None:
    first = results_path(isolated, "default", TODAY)
    assert first.name == "2026-12-20-default.md"
    first.write_text("x")
    assert results_path(isolated, "default", TODAY).name == "2026-12-20-default-2.md"


def test_render_results_totals() -> None:
    spec = _spec()
    task = _task("changes")
    runs = [
        EvalRun(task, 1, make_result(spec)),
        EvalRun(task, 2, make_result(spec, TaskStatus.failed)),
        EvalRun(task, 3, None, error="sandbox exploded"),
    ]
    profile = AgentProfile(name="default", model=ModelRef(model="m"))
    text = render_results(runs, profile=profile, repeat=3, today=TODAY, interrupted=False)
    assert "| t | 1 | yes | succeeded |" in text
    assert "| t | 3 | error |" in text and "sandbox exploded" in text
    assert "Success rate: 1/3 (33%)" in text
    assert "Median time: 4s" in text
    assert "Median cost: $0.0020" in text
    assert "no prices in profile" in text


async def test_eval_command_writes_results(evals: Path, captured: Captured) -> None:
    services = FakeServices()
    code = await eval_command(
        EvalRequest(evals_dir=evals, profile="default", only=[], parallel=2, repeat=2),
        services,
        captured.output,
        today=TODAY,
    )
    assert code == 0
    runner = services.runner_
    assert isinstance(runner, FakeRunner)
    assert len(runner.specs) == 4
    assert services.runner_options[0].console is False
    text = (evals / "results" / "2026-12-20-default.md").read_text()
    assert text.count("| node-api-health |") == 2
    assert "Success rate: 2/4 (50%)" in text  # the ambiguous task "changed files" in the fake, so it fails
    assert "[4/4]" in captured.err


async def test_eval_parallel_limit_is_respected(evals: Path, captured: Captured) -> None:
    running = 0
    peak = 0
    services = FakeServices()

    class Counting(FakeRunner):
        async def run(self, spec: TaskSpec, *, cancel: asyncio.Event | None = None):  # type: ignore[override]
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            try:
                await asyncio.sleep(0.01)
                return make_result(spec)
            finally:
                running -= 1

    services.runner_ = Counting(services.sandboxes_)
    await eval_command(
        EvalRequest(evals_dir=evals, profile="default", only=[], parallel=2, repeat=3),
        services,
        captured.output,
        today=TODAY,
    )
    assert peak == 2


async def test_eval_ctrl_c_writes_partial_results(evals: Path, captured: Captured) -> None:
    services = FakeServices()
    runner = FakeRunner(services.sandboxes_, hang=True)
    services.runner_ = runner
    presses: list[object] = []
    job = asyncio.ensure_future(
        eval_command(
            EvalRequest(evals_dir=evals, profile="default", only=[], parallel=1, repeat=2),
            services,
            captured.output,
            today=TODAY,
            interrupts=InterruptOptions(install_signal_handler=False, presses_hook=presses.append),
        )
    )
    await runner.started.wait()
    press = presses[0]
    assert callable(press)
    press()
    assert await asyncio.wait_for(job, 2) == EXIT_INTERRUPTED
    assert len(runner.specs) == 1  # no new run started after Ctrl-C
    text = (evals / "results" / "2026-12-20-default.md").read_text()
    assert "interrupted, partial results" in text
    assert services.sandboxes_.sandboxes == {}


async def test_eval_bad_options(evals: Path, captured: Captured) -> None:
    with pytest.raises(ConfigError):
        await eval_command(
            EvalRequest(evals_dir=evals, profile="default", only=[], parallel=0, repeat=1),
            FakeServices(),
            captured.output,
        )
