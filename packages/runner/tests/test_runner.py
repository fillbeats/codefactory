"""TaskRunner behaviour on every path (brief §6 test 4), with fakes for sandbox and repo and a scripted agent."""

from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

import codefactory.runner.runner as runner_mod
from codefactory.agent import ANSWER_WRAP_UP, CHANGE_WRAP_UP, AgentEvent, AgentWorkspace, OutcomeKind
from codefactory.agent.testing import LocalAgentWorkspace, Script
from codefactory.contracts import (
    ErrorInfo,
    GitHubRepoSource,
    LimitOverrides,
    LocalRepoSource,
    TaskEventKind,
    TaskSpec,
    TaskStatus,
)
from codefactory.core import AgentError, SandboxError, Settings, new_id
from codefactory.runner import ProfileStore
from codefactory.runner.safety import pool_spec
from codefactory.sandbox.base import DiskUse, StoppedBy
from codefactory.sandbox.testing import FakeSandboxProvider as PoolSandboxes
from codefactory.sandbox.warm_pool import WarmPoolProvider

from .fakes import RecordingSink, make_rig


def spec(**kw: object) -> TaskSpec:
    base: dict[str, object] = {
        "id": new_id(),
        "prompt": "Add HELLO.md",
        "repo": LocalRepoSource(path="/repos/fixture"),
        "profile": "test",
    }
    base.update(kw)
    return TaskSpec.model_validate(base)


async def write_hello(ws: AgentWorkspace) -> None:
    await ws.upload(b"hello\n", f"{ws.workdir}/HELLO.md")


def ev(kind: TaskEventKind, summary: str) -> AgentEvent:
    return AgentEvent(at=datetime.now(UTC), kind=kind, summary=summary, raw={"_class": "ActionEvent", "n": summary})


AGENT_EVENTS = [
    ev(TaskEventKind.command, "ls"),
    ev(TaskEventKind.file_edit, "created HELLO.md"),
    ev(TaskEventKind.agent_message, "Done"),
]


def statuses(sink: RecordingSink) -> list[str]:
    return [e.data["status"] for e in sink.events if e.kind is TaskEventKind.status and "status" in e.data]


async def test_a_key_in_the_change_is_told(tmp_path: Path) -> None:
    secret = "8f3a9b2c4d5e6f708192a3b4c5d6e7f8"  # noqa: S105 - made up

    async def write(ws: AgentWorkspace) -> None:
        await ws.upload(f"import os\nKEY = '{secret}'\n".encode(), f"{ws.workdir}/mail.py")

    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, act=write))
    result = await rig.runner.run(spec(prompt=f"Send mails. Our key is {secret}"))
    assert result.status is TaskStatus.succeeded, result.error
    assert result.diff_stats is not None and result.diff_stats.keys == ["mail.py:2"]
    (told,) = [e for e in rig.sink.events if e.data.get("stage") == "keys_in_change"]
    assert "mail.py:2" in told.summary and secret not in told.model_dump_json()


async def test_the_sandbox_gets_the_users_variables_but_not_instead_of_ours(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, act=write_hello))
    rig.runner._sandbox_env = {"NPM_TOKEN": "t", "CI": "false"}  # pyright: ignore[reportPrivateUsage]
    await rig.runner.run(spec())
    asked = rig.sandboxes.specs[0].env
    assert (asked["NPM_TOKEN"], asked["CI"]) == ("t", "true")


async def test_happy_path(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, act=write_hello, summary="Added HELLO.md"))
    s = spec(checks=["test -f HELLO.md", "grep -q hello HELLO.md"])
    result = await rig.runner.run(s)

    assert result.status is TaskStatus.succeeded, result.error
    assert result.error is None
    assert result.agent_finished
    assert result.summary == "Added HELLO.md"
    assert result.diff_stats is not None
    assert (result.diff_stats.files_changed, result.diff_stats.insertions, result.diff_stats.files) == (
        1,
        1,
        ["HELLO.md"],
    )
    assert [c.passed for c in result.checks] == [True, True]
    assert result.metrics.model == "test-model"
    assert result.metrics.cost_usd == 0.01

    # events: gapless seq, the statuses in order, agent events forwarded with their raw records
    seqs = [e.seq for e in rig.sink.events]
    assert seqs == list(range(1, len(seqs) + 1))
    assert statuses(rig.sink) == ["provisioning", "preparing_repo", "running_agent", "checking", "succeeded"]
    assert [e.summary for e in rig.sink.events if e.kind is TaskEventKind.command] == ["ls"]
    assert len(rig.sink.raws) == 3
    assert [e.kind for e in rig.sink.events].count(TaskEventKind.check) == 2

    # the sandbox is gone and the session closed; the prompt was framed
    assert rig.sandboxes.alive == set()
    session = rig.engine.sessions[0]
    assert session.closed
    assert "<task>\nAdd HELLO.md" in session.prompts[0]
    assert "/workspace/project" in session.prompts[0]

    # artifacts
    d = rig.artifacts_root / s.id
    for name in (
        "task.json",
        "events.jsonl",
        "raw-events.jsonl",
        "diff.patch",
        "checks/1.log",
        "result.json",
        "sandbox.log",
    ):
        assert (d / name).is_file(), name
    assert "+hello" in (d / "diff.patch").read_text()
    sandbox_log = (d / "sandbox.log").read_text()
    assert "sess-key" not in sandbox_log and "[REDACTED]" in sandbox_log
    stored = json.loads((d / "result.json").read_text())
    assert stored["status"] == "succeeded"
    lines = (d / "events.jsonl").read_text().splitlines()
    assert len(lines) == len(rig.sink.events)
    assert result.artifacts_path == str(d)


async def test_no_changes_still_runs_checks(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, summary="Nothing to do: the task is unclear."))
    result = await rig.runner.run(spec(checks=["true"]))
    assert result.status is TaskStatus.failed
    assert result.error is not None and result.error.code == "no_changes"
    assert [c.passed for c in result.checks] == [True]  # evals score "explanation" tasks on this (WS-2 R-2)


async def test_failing_check(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(act=write_hello))
    result = await rig.runner.run(spec(checks=["true", "echo boom >&2; exit 3"]))
    assert result.status is TaskStatus.failed
    assert result.error is not None and result.error.code == "checks_failed"
    assert result.checks[1].exit_code == 3
    assert "boom" in result.checks[1].output_tail
    assert "boom" in (rig.artifacts_root / result.task_id / "checks" / "2.log").read_text()


async def test_timeout_stops_the_agent_and_cleans_up(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(act=write_hello, hang=True))
    started = time.monotonic()
    result = await rig.runner.run(spec(limits=LimitOverrides(max_wall_seconds=1), checks=["true"]))
    assert time.monotonic() - started < 10
    assert result.status is TaskStatus.timed_out
    assert rig.engine.sessions[0].cancelled
    assert result.checks == []  # checks are skipped when the agent did not finish
    assert result.diff_stats is not None and result.diff_stats.files_changed == 1  # partial work is still shown
    assert rig.sandboxes.alive == set()


async def test_cancel_during_the_agent(tmp_path: Path) -> None:
    cancel = asyncio.Event()

    async def cancelled_now(_ws: AgentWorkspace) -> None:
        cancel.set()

    rig = make_rig(tmp_path, Script(act=cancelled_now, hang=True))
    result = await rig.runner.run(spec(), cancel=cancel)
    assert result.status is TaskStatus.cancelled
    assert rig.engine.sessions[0].cancelled
    assert rig.sandboxes.alive == set()
    assert statuses(rig.sink)[-1] == "cancelled"


async def test_cancel_before_start_never_starts_the_agent(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script())
    cancel = asyncio.Event()
    cancel.set()
    result = await rig.runner.run(spec(), cancel=cancel)
    assert result.status is TaskStatus.cancelled
    assert rig.sandboxes.created and rig.sandboxes.alive == set()  # created, then destroyed
    assert all(not s.prompts for s in rig.engine.sessions)


async def test_cancel_while_waiting_for_the_sandbox(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script())
    rig.sandboxes.hang_ready = True
    cancel = asyncio.Event()
    asyncio.get_running_loop().call_later(0.2, cancel.set)
    result = await asyncio.wait_for(rig.runner.run(spec(), cancel=cancel), 5)
    assert result.status is TaskStatus.cancelled
    assert rig.sandboxes.alive == set()


async def test_budget_limit(tmp_path: Path) -> None:
    error = ErrorInfo(code="budget_exceeded", message="The cost budget for this task was reached.")
    rig = make_rig(
        tmp_path, Script(act=write_hello, outcome_kind=OutcomeKind.budget_exceeded, error=error, summary=None)
    )
    result = await rig.runner.run(spec(checks=["true"]))
    assert result.status is TaskStatus.budget_exceeded
    assert result.error == error
    assert result.checks == []
    assert result.diff_stats is not None and result.diff_stats.files_changed == 1


@pytest.mark.parametrize("kind", [OutcomeKind.max_iterations, OutcomeKind.stuck, OutcomeKind.error])
async def test_agent_stopping_early_is_failed(tmp_path: Path, kind: OutcomeKind) -> None:
    error = ErrorInfo(code=kind.value, message="stopped")
    rig = make_rig(tmp_path, Script(outcome_kind=kind, error=error, summary=None))
    result = await rig.runner.run(spec())
    assert result.status is TaskStatus.failed
    assert result.error == error


async def test_engine_error_is_reported_and_cleaned_up(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script())
    rig.engine.open_error = AgentError("version_mismatch", "Rebuild the sandbox image.")
    result = await rig.runner.run(spec())
    assert result.status is TaskStatus.failed
    assert result.error == ErrorInfo(code="version_mismatch", message="Rebuild the sandbox image.")
    assert rig.sandboxes.alive == set()


async def test_a_bug_becomes_internal_error_and_is_cleaned_up(tmp_path: Path) -> None:
    async def boom(ws: AgentWorkspace) -> None:
        raise RuntimeError("secret detail sk-abc123def456ghi789jkl012mno")

    rig = make_rig(tmp_path, Script(act=boom))
    result = await rig.runner.run(spec())
    # the scripted agent's own failure surfaces as an agent problem, never as a crash of the runner
    assert result.status in (TaskStatus.failed,)
    assert rig.sandboxes.alive == set()
    assert "sk-abc123" not in (rig.artifacts_root / result.task_id / "result.json").read_text()


async def test_sandbox_failure(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script())
    rig.sandboxes.fail_create = True
    result = await rig.runner.run(spec())
    assert result.status is TaskStatus.failed
    assert result.error is not None and result.error.code == "docker_unavailable"
    assert rig.engine.sessions == []


async def test_unknown_profile_creates_nothing(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script())
    result = await rig.runner.run(spec(profile="nope"))
    assert result.error is not None and result.error.code == "unknown_profile"
    assert rig.sandboxes.created == []


async def test_task_cancellation_propagates_after_cleanup(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(hang=True))
    task = asyncio.create_task(rig.runner.run(spec()))
    await asyncio.sleep(0.3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert rig.sandboxes.created and rig.sandboxes.alive == set()
    assert rig.engine.sessions[0].closed


async def test_a_broken_sink_does_not_fail_the_run(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(act=write_hello), extra_sinks=[RecordingSink(fail=True)])
    result = await rig.runner.run(spec())
    assert result.status is TaskStatus.succeeded


async def test_check_files_are_staged_after_the_diff(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(act=write_hello))
    result = await rig.runner.run(
        spec(checks=["test -f .cf-hidden/check.sh && sh .cf-hidden/check.sh"]),
        check_files={".cf-hidden/check.sh": "grep -q hello HELLO.md\n"},
    )
    assert result.status is TaskStatus.succeeded, result.error
    assert result.diff_stats is not None and result.diff_stats.files == ["HELLO.md"]  # hidden files are not in the diff


async def test_check_files_cannot_escape_the_repo(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(act=write_hello))
    result = await rig.runner.run(spec(checks=["true"]), check_files={"../escape.sh": "x"})
    assert result.error is not None and result.error.code == "bad_check_file"
    assert rig.sandboxes.alive == set()


async def test_keep_sandbox(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(act=write_hello))
    await rig.runner.run(spec(), keep_sandbox=True)
    assert len(rig.sandboxes.alive) == 1


async def test_destroy_failure_is_reported_not_raised(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(act=write_hello))
    rig.sandboxes.fail_destroy = True
    result = await rig.runner.run(spec())
    assert result.status is TaskStatus.succeeded
    assert any("Could not remove the sandbox" in e.summary for e in rig.sink.events)


async def test_secrets_in_agent_events_are_redacted_in_artifacts(tmp_path: Path) -> None:
    token = "ghp_" + "b" * 36
    leaky = AgentEvent(
        at=datetime.now(UTC),
        kind=TaskEventKind.command,
        summary="push",
        data={"command": f"git push https://{token}@github.com/o/r"},
        raw={"token": token},
    )
    rig = make_rig(tmp_path, Script(events=[leaky], act=write_hello))
    result = await rig.runner.run(spec())
    d = rig.artifacts_root / result.task_id
    for name in ("events.jsonl", "raw-events.jsonl"):
        assert token not in (d / name).read_text(), name


async def test_sandbox_spec_uses_settings_and_limits(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(act=write_hello))
    await rig.runner.run(spec(limits=LimitOverrides(max_wall_seconds=120)))
    (sbx,) = rig.sandboxes.specs
    assert sbx.image == "codefactory-sandbox:local"
    assert sbx.ttl_seconds == 120 + 1800
    assert sbx.labels["codefactory.profile"] == "test"


async def test_hidden_checks_dir_is_staged_after_the_diff(tmp_path: Path) -> None:
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    (hidden / "check.sh").write_text("grep -q hello HELLO.md\n")
    rig = make_rig(tmp_path, Script(act=write_hello))
    result = await rig.runner.run(spec(checks=["sh .cf-hidden/check.sh"], hidden_checks_dir=str(hidden)))
    assert result.status is TaskStatus.succeeded, (result.error, result.checks)
    assert result.diff_stats is not None and result.diff_stats.files == ["HELLO.md"]
    assert ".cf-hidden" not in (rig.artifacts_root / result.task_id / "diff.patch").read_text()


async def test_workspace_secrets_are_withheld_without_the_network_allowlist(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(act=write_hello))
    result = await rig.runner.run(spec(checks=['test -z "$DB_PASSWORD"']), check_env={"DB_PASSWORD": "fake-value-1"})
    assert [c.passed for c in result.checks] == [True], "the open-network default never hands secrets to checks"
    assert any(e.data.get("stage") == "secrets_withheld" for e in rig.sink.events)


async def test_a_setting_kept_with_the_secrets_does_not_blank_out_what_a_check_says(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(act=write_hello), settings=Settings(sandbox_network="allowlist"))
    env = {"NODE_ENV": "test", "DB_PASSWORD": "fake-value-1"}
    result = await rig.runner.run(spec(checks=['echo "1 test failed: $NODE_ENV $DB_PASSWORD"']), check_env=env)
    assert result.checks[0].output_tail.strip() == "1 test failed: test [REDACTED]"


async def test_workspace_secrets_reach_the_checks_only_and_never_the_output(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(act=write_hello), settings=Settings(sandbox_network="allowlist"))
    secret = "s3cret-value-for-db"  # noqa: S105 - a fake value for the test
    checks = ['test "$DB_PASSWORD" = "s3cret-value-for-db"', 'echo "password is $DB_PASSWORD"']
    result = await rig.runner.run(spec(checks=checks), check_env={"DB_PASSWORD": secret})
    assert [c.passed for c in result.checks] == [True, True]
    assert secret not in result.checks[1].output_tail and "[REDACTED]" in result.checks[1].output_tail
    logs = "".join(p.read_text() for p in (rig.artifacts_root / result.task_id / "checks").iterdir())
    assert secret not in logs
    workspace = rig.engine.sessions[0].workspace
    assert isinstance(workspace, LocalAgentWorkspace)
    env_files = [c for c in workspace.commands if "cf-check-env-" in c]
    assert env_files and any(c.startswith("rm -f ") for c in env_files)
    assert not list(Path("/tmp").glob("cf-check-env-*"))  # noqa: S108, ASYNC240 - the test workspace uses the host /tmp


async def test_an_answer_task_succeeds_with_the_agents_answer_and_no_changes(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, summary="## Overview\nA small Node API with a todo store."))
    result = await rig.runner.run(spec(checks=[]).model_copy(update={"expect": "answer"}))
    assert result.status is TaskStatus.succeeded, result.error
    assert result.summary is not None and result.summary.startswith("## Overview")
    assert result.delivery is None
    assert "Do not modify, create or delete any file" in rig.engine.sessions[0].prompts[0]


async def test_an_answer_task_has_a_low_step_limit_a_wrap_up_and_no_checks(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, summary="## Overview"))
    result = await rig.runner.run(spec(checks=["false"]).model_copy(update={"expect": "answer"}))
    assert result.status is TaskStatus.succeeded, result.error
    assert rig.engine.limits[0].max_iterations == Settings().answer_max_iterations
    session = rig.engine.sessions[0]
    assert session.wrap_ups == [ANSWER_WRAP_UP]
    assert session.require_finish == [False]  # an answer is a plain reply
    assert f"at most {Settings().answer_max_iterations} steps" in session.prompts[0]
    assert result.checks == []  # a question runs no checks (the failing one above would fail a change task)


async def test_an_answer_task_keeps_a_lower_step_limit(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, summary="ok"))
    task = spec(checks=[], limits=LimitOverrides(max_iterations=4)).model_copy(update={"expect": "answer"})
    await rig.runner.run(task)
    assert rig.engine.limits[0].max_iterations == 4


async def test_a_change_task_has_its_own_step_limit_and_a_stop_and_report_wrap_up(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, act=write_hello))
    await rig.runner.run(spec())
    steps = rig.engine.limits[0].max_iterations
    assert steps <= Settings().change_max_iterations  # the profile's own lower limit wins
    assert rig.engine.sessions[0].wrap_ups == [CHANGE_WRAP_UP]
    assert rig.engine.sessions[0].require_finish == [True]  # a plain reply gets one reminder to continue or finish
    assert f"at most {steps} steps" in rig.engine.sessions[0].prompts[0]


async def test_a_change_task_is_capped_at_change_max_iterations(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, act=write_hello), settings=Settings(change_max_iterations=12))
    await rig.runner.run(spec())
    assert rig.engine.limits[0].max_iterations == 12
    assert "Verify once" in rig.engine.sessions[0].prompts[0]


async def test_an_answer_task_without_an_answer_fails(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, summary="  "))
    result = await rig.runner.run(spec(checks=[]).model_copy(update={"expect": "answer"}))
    assert result.status is TaskStatus.failed
    assert result.error is not None and result.error.code == "no_answer"


async def test_a_change_finished_only_in_the_step_limit_wrap_up_is_unfinished_and_resumable(tmp_path: Path) -> None:
    # Harness eval P5: the wrap-up said "the screen does not have the memory keys yet" and the task was succeeded.
    report = "Memory logic and tests done; the calculator screen does not have the keys yet."
    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, act=write_hello, summary=report, wrapped_up=True))
    result = await rig.runner.run(spec(checks=["true"]))
    assert result.status is TaskStatus.failed
    assert result.error is not None and result.error.code == "max_iterations"
    assert result.summary == report, "the agent's report is kept for the user"
    assert not result.agent_finished
    assert result.checks == [], "unfinished work is not checked"
    assert result.diff_stats is not None and result.diff_stats.files == ["HELLO.md"], "the work is saved for resume"


async def test_an_answer_given_in_the_step_limit_wrap_up_is_still_the_answer(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, summary="Best answer from what I read.", wrapped_up=True))
    result = await rig.runner.run(spec(checks=[]).model_copy(update={"expect": "answer"}))
    assert result.status is TaskStatus.succeeded, result.error
    assert result.summary == "Best answer from what I read."


async def test_the_sandbox_never_waits_for_a_person(tmp_path: Path) -> None:
    # Harness eval P3: `npx tsc` waited 240 s at "Ok to proceed? (y)"; npm_config_yes=false makes npx refuse instead.
    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, act=write_hello))
    await rig.runner.run(spec())
    (sandbox_spec,) = rig.sandboxes.specs
    assert sandbox_spec.env["npm_config_yes"] == "false"
    assert sandbox_spec.env["CI"] == "true"
    assert sandbox_spec.env["GIT_TERMINAL_PROMPT"] == "0"


async def test_a_change_task_that_asks_the_user_delivers_nothing(tmp_path: Path) -> None:
    # Harness eval R1: "match our brand theme" got an unrequested refactor marked succeeded. Now the agent asks.
    question = "QUESTION: Which brand colours should I use? None are defined in the repository."
    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, summary=question))
    result = await rig.runner.run(spec(checks=["true"]))
    assert result.status is TaskStatus.failed
    assert result.error is not None and result.error.code == "needs_input"
    assert result.error.message == "Which brand colours should I use? None are defined in the repository."
    assert result.checks == [] and result.delivery is None


async def test_a_question_is_never_delivered_even_with_changes(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, act=write_hello, summary="question: which colours?"))
    result = await rig.runner.run(spec(checks=["true"]))
    assert result.status is TaskStatus.failed and result.error is not None and result.error.code == "needs_input"
    assert result.checks == []


async def test_the_agent_is_told_the_checks_but_not_the_hidden_ones(tmp_path: Path) -> None:
    """Review finding: the agent never saw the task's checks, so one it did not think of failed after it finished."""
    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, act=write_hello, summary="Added HELLO.md"))
    await rig.runner.run(spec(checks=["npm run typecheck", 'node --test ".cf-hidden/*.test.js"']))
    prompt = rig.engine.sessions[0].prompts[0]
    assert "These commands must pass" in prompt and "- `npm run typecheck`" in prompt
    assert ".cf-hidden" not in prompt


async def test_the_agent_is_told_only_of_commands_that_are_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In host mode the prompt named cf-live and cf-preview, which only Code Factory's image has."""
    programs = tmp_path / "programs"
    programs.mkdir()
    for folder in ("without", "with"):
        (tmp_path / folder).mkdir()
    monkeypatch.setenv("PATH", f"{programs}:/usr/bin:/bin")
    rig = make_rig(tmp_path / "without", Script(events=AGENT_EVENTS, act=write_hello, summary="Added HELLO.md"))
    await rig.runner.run(spec(checks=[]))
    prompt = rig.engine.sessions[0].prompts[0]
    assert "cf-live" not in prompt and "what you start ends with the task" in prompt

    for name in ("cf-live", "cf-preview"):
        (programs / name).write_text("#!/bin/sh\nexit 1\n")
        (programs / name).chmod(0o755)
    rig = make_rig(tmp_path / "with", Script(events=AGENT_EVENTS, act=write_hello, summary="Added HELLO.md"))
    await rig.runner.run(spec(checks=[]))
    prompt = rig.engine.sessions[0].prompts[0]
    assert "`cf-live 3000" in prompt and "Here it ends with the task" in prompt and "`cf-attack" not in prompt


async def test_a_question_is_not_told_about_checks(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, summary="## Overview"))
    await rig.runner.run(spec(checks=["npm test"]).model_copy(update={"expect": "answer"}))
    assert "These commands must pass" not in rig.engine.sessions[0].prompts[0]


async def write_hello_and_build_output(ws: AgentWorkspace) -> None:
    await write_hello(ws)
    await ws.upload(b"\x00", f"{ws.workdir}/__pycache__/m.cpython-312.pyc")
    await ws.upload(b"x", f"{ws.workdir}/node_modules/left-pad/index.js")


async def test_build_output_the_agent_left_is_not_part_of_the_change(tmp_path: Path) -> None:
    """Review finding: in a repository without a .gitignore, __pycache__/ or node_modules/ went into the commit."""
    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, act=write_hello_and_build_output, summary="Added HELLO.md"))
    result = await rig.runner.run(spec())
    assert result.status is TaskStatus.succeeded, result.error
    assert result.diff_stats is not None and result.diff_stats.files == ["HELLO.md"]


async def write_code_with_key_names(ws: AgentWorkspace) -> None:
    code = (
        "export function discountFor(code) {\n"
        "  const key = String(code).trim().toUpperCase();\n"
        "  const apiKey = process.env.SHOP_API_KEY;\n"
        "  return { key, apiKey };\n"
        "}\n"
        "const leaked = 'ghp_abcdefghijklmnopqrstuvwxyz0123456789';\n"
    )
    await ws.upload(code.encode(), f"{ws.workdir}/src/pricing.js")


async def test_the_saved_diff_keeps_the_agents_code_and_still_hides_tokens(tmp_path: Path) -> None:
    """Harness eval C2: the saved diff went through the log scrubber, whose name=value rule turned
    `const key = String(code).trim().toUpperCase();` into `const key = [REDACTED];`, so resuming (or anyone
    applying the saved work) got code that does not run."""
    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, act=write_code_with_key_names, summary="Added pricing"))
    s = spec()
    await rig.runner.run(s)
    patch = (rig.artifacts_root / s.id / "diff.patch").read_text()
    assert "+  const key = String(code).trim().toUpperCase();" in patch
    assert "+  const apiKey = process.env.SHOP_API_KEY;" in patch
    assert "ghp_abcdefghijklmnopqrstuvwxyz0123456789" not in patch  # a real token shape is still replaced


async def test_a_change_the_agent_reports_as_incomplete_is_not_delivered_and_can_be_resumed(tmp_path: Path) -> None:
    """Harness eval P5: on its last step the agent called finish saying "npm test fails and npm run build did not
    run", and with no checks configured the change was committed and offered for push."""
    summary = "INCOMPLETE: the keys are wired, but npm test fails (memory.test.mjs) and the build did not run."
    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, act=write_hello, summary=summary))
    s = spec()
    result = await rig.runner.run(s)
    assert result.status is TaskStatus.failed
    assert result.error is not None and result.error.code == "incomplete"
    assert result.delivery is None and result.checks == []
    assert result.summary is not None and result.summary.startswith("the keys are wired")
    assert result.diff_stats is not None and result.diff_stats.files == ["HELLO.md"]  # saved for a resume
    assert "+hello" in (rig.artifacts_root / s.id / "diff.patch").read_text()
    assert "INCOMPLETE:" in rig.engine.sessions[0].prompts[0]  # the agent is told how to say so


async def test_incomplete_in_an_answer_is_just_text(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, summary="INCOMPLETE: docs are thin, here is what I found"))
    result = await rig.runner.run(spec(checks=[]).model_copy(update={"expect": "answer"}))
    assert result.status is TaskStatus.succeeded


async def write_hello_and_screenshots(ws: AgentWorkspace) -> None:
    await write_hello(ws)
    await ws.upload(b"\xff\xd8\xff\xe0desktop", "/workspace/.cf-previews/home-desktop.jpg")
    await ws.upload(b"\x89PNGmobile", "/workspace/.cf-previews/home-mobile.png")
    await ws.upload(b"not an image", "/workspace/.cf-previews/fake.jpg")
    await ws.upload(b"notes", "/workspace/.cf-previews/notes.txt")


async def test_the_agents_last_screenshots_are_kept_with_the_task(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, act=write_hello_and_screenshots, summary="Added HELLO.md"))
    s = spec()
    result = await rig.runner.run(s)
    assert result.status is TaskStatus.succeeded, result.error
    assert result.previews == ["home-desktop.jpg", "home-mobile.png"]  # only real images, by name
    assert (rig.artifacts_root / s.id / "previews" / "home-desktop.jpg").read_bytes() == b"\xff\xd8\xff\xe0desktop"
    assert result.diff_stats is not None and result.diff_stats.files == ["HELLO.md"]  # outside the repository


async def write_hello_and_awkward_previews(ws: AgentWorkspace) -> None:
    await write_hello(ws)
    await ws.upload(b"\xff\xd8\xff\xe0desktop", "/workspace/.cf-previews/home-desktop.jpg")
    await ws.upload(b"\xff\xd8\xff\xe0secret", "/workspace/outside.jpg")
    result = await ws.execute(
        "cd /workspace/.cf-previews && sleep 0.05 && mkdir dir.png && ln -s ../outside.jpg link.jpg && "
        "printf '\\377\\330\\377' > big.jpg && head -c 3145728 /dev/zero >> big.jpg"
    )
    assert result.exit_code == 0, result.stderr


async def test_one_odd_entry_does_not_lose_the_screenshots(tmp_path: Path) -> None:
    """Review of D-24: a directory named x.png made the download raise and every preview was lost; a symlink was
    followed out of the folder; a huge file was downloaded whole before the size check."""
    rig = make_rig(
        tmp_path, Script(events=AGENT_EVENTS, act=write_hello_and_awkward_previews, summary="Added HELLO.md")
    )
    result = await rig.runner.run(spec())
    assert result.status is TaskStatus.succeeded, result.error
    assert result.previews == ["home-desktop.jpg"]


async def test_a_task_without_screenshots_has_none(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, act=write_hello, summary="Added HELLO.md"))
    assert (await rig.runner.run(spec())).previews == []


# ------------------------------------------------------------------ live apps (1.9.0)


def fake_cf_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, report: str) -> Path:
    """A cf-live on PATH that answers --ensure with ``report`` and logs how it was called."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    calls = tmp_path / "cf-live-calls"
    script = bin_dir / "cf-live"
    script.write_text(f"#!/bin/bash\necho \"$*\" >> {calls}\necho 'cf-live: checking'\necho '{report}'\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    return calls


async def test_a_shared_app_stays_running_for_the_user_and_its_sandbox_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = fake_cf_live(
        tmp_path, monkeypatch, '{"ok":true,"port":5173,"title":"Portfolio\\u001b[31m","restarted":true}'
    )
    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, act=write_hello, summary="Added HELLO.md"), keep_live=True)
    result = await rig.runner.run(spec())
    assert result.status is TaskStatus.succeeded, result.error
    assert result.live is not None
    assert (result.live.port, result.live.upstream_url) == (5173, "http://127.0.0.1:59000")
    assert result.live.title.startswith("Portfolio") and "\x1b" not in result.live.title  # printable only
    assert result.live.sandbox_id in rig.sandboxes.alive  # kept running, not destroyed
    assert calls.read_text().strip() == "--ensure --json"  # restarted whatever stopped with the agent's terminal
    assert any(e.data.get("stage") == "live" for e in rig.sink.events)


async def test_without_keep_live_nothing_is_kept_and_cf_live_is_not_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = fake_cf_live(tmp_path, monkeypatch, '{"ok":true,"port":5173,"title":"Portfolio"}')
    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, act=write_hello, summary="Added HELLO.md"))
    result = await rig.runner.run(spec())
    assert result.status is TaskStatus.succeeded and result.live is None
    assert not rig.sandboxes.alive and not calls.exists()


async def test_no_shared_app_or_one_that_will_not_start_means_no_live_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for report, told in (
        ('{"ok":false,"reason":"nothing shared"}', False),
        ('{"ok":false,"reason":"the app did not start again","port":3000}', True),
        ("not json at all", False),
    ):
        root = tmp_path / str(abs(hash(report)))
        root.mkdir()
        fake_cf_live(root, monkeypatch, report)
        rig = make_rig(root, Script(events=AGENT_EVENTS, act=write_hello, summary="Added HELLO.md"), keep_live=True)
        result = await rig.runner.run(spec())
        assert result.status is TaskStatus.succeeded and result.live is None, report
        assert not rig.sandboxes.alive, report
        assert any(e.data.get("stage") == "live_failed" for e in rig.sink.events) is told, report


async def test_a_failed_task_never_keeps_its_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = fake_cf_live(tmp_path, monkeypatch, '{"ok":true,"port":5173,"title":"Portfolio"}')
    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, act=write_hello, summary="Added HELLO.md"), keep_live=True)
    result = await rig.runner.run(spec(checks=["exit 3"]))
    assert result.status is TaskStatus.failed and result.live is None
    assert not rig.sandboxes.alive and not calls.exists()


async def test_an_app_the_agent_was_asked_to_run_stays_running_for_a_question_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_app (1.9.0) is a question task: nothing changes, and the app the agent started is the result."""
    fake_cf_live(tmp_path, monkeypatch, '{"ok":true,"port":3000,"title":"UcsCrm"}')
    rig = make_rig(
        tmp_path, Script(events=AGENT_EVENTS, summary="Running: open /login, demo admin@ucs.test"), keep_live=True
    )
    result = await rig.runner.run(spec(checks=[]).model_copy(update={"expect": "answer"}))
    assert result.status is TaskStatus.succeeded, result.error
    assert result.live is not None and result.live.port == 3000
    assert result.live.sandbox_id in rig.sandboxes.alive


async def test_a_question_without_an_answer_keeps_no_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = fake_cf_live(tmp_path, monkeypatch, '{"ok":true,"port":3000,"title":"UcsCrm"}')
    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, summary=""), keep_live=True)
    result = await rig.runner.run(spec(checks=[]).model_copy(update={"expect": "answer"}))
    assert result.status is TaskStatus.failed and result.live is None
    assert not rig.sandboxes.alive and not calls.exists()


async def test_a_github_task_gets_its_users_package_cache_and_a_local_one_none(tmp_path: Path) -> None:
    from codefactory.contracts import GitHubRepoSource
    from codefactory.runner.runner import cache_volume_for

    def gh(user: str, repository: str = "acme/web") -> TaskSpec:
        return spec(checks=[]).model_copy(
            update={"repo": GitHubRepoSource(repository=repository, user_id=user, connection_id="conn-1")}
        )

    a, b = cache_volume_for(gh("user-a")), cache_volume_for(gh("user-b"))
    assert a is not None and a.startswith("cf-cache-") and len(a) == len("cf-cache-") + 16
    assert a == cache_volume_for(gh("user-a")) and a != b  # the same for one user, never shared between users
    # A hostile repository's code can write to its cache: the next repository must not install from it.
    assert cache_volume_for(gh("user-a", "evil/repo")) != a and cache_volume_for(gh("user-a", "Acme/Web")) == a
    assert cache_volume_for(spec()) is None  # local runs (cf run, the evals) leave no volumes behind
    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, act=write_hello, summary="Added HELLO.md"))
    await rig.runner.run(gh("user-a"))
    assert rig.sandboxes.specs[-1].cache_volume == a
    (tmp_path / "off").mkdir()
    off = make_rig(
        tmp_path / "off",
        Script(events=AGENT_EVENTS, act=write_hello, summary="Added HELLO.md"),
        settings=Settings(package_cache=False),
    )
    await off.runner.run(gh("user-a"))
    assert off.sandboxes.specs[-1].cache_volume is None


async def test_the_change_of_a_stopped_task_is_saved_before_anything_that_takes_long(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A machine whose connection ended waits two minutes for its tasks. Starting the app again, for screenshots nobody
    needs, could take longer: the change was lost with the task."""
    calls = fake_cf_live(tmp_path, monkeypatch, '{"ok":true,"port":8081,"title":"Shop"}')
    preview = tmp_path / "bin" / "cf-preview"
    preview.write_text(f"#!/bin/bash\ntouch {tmp_path}/taking\nsleep 8\n")
    preview.chmod(0o755)
    cancel = asyncio.Event()

    async def start_app(ws: AgentWorkspace) -> None:
        await write_hello(ws)
        await ws.upload(b'{"port": 8081}', "/workspace/.cf-live/state.json")

    async def stop_when_taking() -> None:
        while not (tmp_path / "taking").exists():  # noqa: ASYNC110
            await asyncio.sleep(0.02)
        cancel.set()

    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, act=start_app, summary="Added HELLO.md"))
    stopper = asyncio.create_task(stop_when_taking())
    running = asyncio.create_task(rig.runner.run(spec(), cancel=cancel))
    await stopper
    stopped = time.monotonic()
    result = await running
    assert time.monotonic() - stopped < 6 and calls.exists()
    assert result.previews == []
    assert result.diff_stats is not None and result.diff_stats.files == ["HELLO.md"]


async def test_code_factory_screenshots_a_running_app_when_the_agent_took_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Native Codex started the app with cf-live but often took no screenshots: the user saw nothing on the card."""
    calls = fake_cf_live(tmp_path, monkeypatch, '{"ok":true,"port":8081,"title":"Swarna"}')
    shots = tmp_path / "sandbox" / ".cf-previews"
    preview = tmp_path / "bin" / "cf-preview"
    preview.write_text(
        f'#!/bin/bash\necho "$*" >> {tmp_path}/cf-preview-calls\nmkdir -p {shots}\n'
        f"printf '\\xff\\xd8\\xff\\xe0shot' > {shots}/app-desktop.jpg\n"
    )
    preview.chmod(0o755)

    async def start_app(ws: AgentWorkspace) -> None:
        await write_hello(ws)
        await ws.upload(b'{"port": 8081}', "/workspace/.cf-live/state.json")

    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, act=start_app, summary="Added HELLO.md"))
    result = await rig.runner.run(spec())
    assert result.status is TaskStatus.succeeded, result.error
    assert result.previews == ["app-desktop.jpg"]
    assert (tmp_path / "cf-preview-calls").read_text().strip() == "http://localhost:8081 --name app"
    assert "--ensure --json" in calls.read_text()
    assert any(e.data.get("stage") == "auto_previews" for e in rig.sink.events)


async def test_no_app_recorded_means_no_screenshots_are_taken(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = fake_cf_live(tmp_path, monkeypatch, '{"ok":true,"port":8081,"title":"Swarna"}')
    rig = make_rig(tmp_path, Script(events=AGENT_EVENTS, act=write_hello, summary="Added HELLO.md"))
    result = await rig.runner.run(spec())
    assert result.previews == [] and not calls.exists()


async def test_what_an_agent_may_report_has_a_limit_and_the_run_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner_mod, "MAX_EVENTS_PER_RUN", 10)
    monkeypatch.setattr(runner_mod, "MAX_RAW_BYTES_PER_RUN", 300)
    steps = [ev(TaskEventKind.command, f"step {n}") for n in range(50)]
    rig = make_rig(tmp_path, Script(events=steps, act=write_hello, summary="Added HELLO.md"))
    result = await rig.runner.run(spec(checks=["true"]))

    assert result.status is TaskStatus.succeeded
    commands = [e.summary for e in rig.sink.events if e.kind is TaskEventKind.command]
    assert commands == [f"step {n}" for n in range(10)]
    notes = [e for e in rig.sink.events if "not recorded" in e.summary]
    assert len(notes) == 1, "said once"
    assert statuses(rig.sink)[-1] == "succeeded", "Code Factory's own events are always kept"
    seqs = [e.seq for e in rig.sink.events]
    assert seqs == list(range(1, len(seqs) + 1))
    assert 0 < len(rig.sink.raws) < 10


# ------------------------------------------------------------------------------------------------- disk limit (D-46)

GB = 1024**3


async def test_a_sandbox_over_its_disk_limit_is_removed_and_the_task_says_why(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(act=write_hello, hang=True), disk_check_s=0.05)
    rig.sandboxes.disk = [DiskUse(1 * GB), SandboxError("docker_error", "busy"), DiskUse(20 * GB), DiskUse(21 * GB)]
    result = await asyncio.wait_for(rig.runner.run(spec(checks=["true"])), 10)
    assert result.status is TaskStatus.failed
    assert result.error is not None and result.error.code == "sandbox_disk_limit"
    assert "more than 20 GB" in result.error.message
    assert result.diff_stats is None and result.checks == [], "the sandbox is gone: nothing was read from it"
    assert rig.sandboxes.alive == set()
    assert "disk_limit" in [e.data.get("stage") for e in rig.sink.events]


async def test_a_disk_that_is_almost_full_stops_the_task_whoever_fills_it(tmp_path: Path) -> None:
    """A user's own computer (D-65). In host mode nothing kept a task from filling it."""
    looks: list[int] = []

    def no_room() -> ErrorInfo | None:
        looks.append(1)
        return ErrorInfo(code="computer_disk_full", message="0.9 GB left") if len(looks) > 3 else None

    rig = make_rig(tmp_path, Script(act=write_hello, hang=True))  # what it wrote is looked at every 15 s only
    rig.runner._no_room, rig.runner._room_check_s = no_room, 0.02  # pyright: ignore[reportPrivateUsage]
    result = await asyncio.wait_for(rig.runner.run(spec(checks=["true"])), 10)
    assert result.status is TaskStatus.failed and result.checks == []
    assert result.error is not None and result.error.code == "computer_disk_full"
    assert rig.sandboxes.alive == set(), "what it wrote is gone, and there is room again"
    assert "disk_limit" in [e.data.get("stage") for e in rig.sink.events]


async def test_the_package_cache_counts_between_the_times_it_is_measured(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(act=write_hello, hang=True), disk_check_s=0.05)
    rig.sandboxes.disk = [DiskUse(1 * GB, cache=15 * GB), DiskUse(6 * GB)]
    result = await asyncio.wait_for(rig.runner.run(spec()), 10)
    assert result.error is not None and result.error.code == "sandbox_disk_limit"


async def test_a_check_over_the_disk_limit_fails_for_that_reason(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(act=write_hello), disk_check_s=0.2)
    rig.sandboxes.disk = [DiskUse(30 * GB)]
    result = await asyncio.wait_for(rig.runner.run(spec(checks=["sleep 1; exit 1"])), 15)
    assert result.status is TaskStatus.failed
    assert result.error is not None and result.error.code == "sandbox_disk_limit"


@pytest.mark.parametrize(
    ("by", "code", "says"),
    [
        ("disk", "sandbox_disk_limit", "more than 20 GB"),
        ("memory", "sandbox_memory_limit", "more than 4 GB of memory"),
        ("other", "sandbox_stopped", "Start the task again"),
        ("gone", "sandbox_stopped", "Start the task again"),
    ],
)
async def test_a_sandbox_that_ends_under_the_agent_ends_the_task_and_says_why(
    tmp_path: Path, by: StoppedBy, code: str, says: str
) -> None:
    """D-49: Kubernetes ends a pod over its limits itself; the agent would wait for a server that is gone."""
    rig = make_rig(tmp_path, Script(act=write_hello, hang=True), disk_check_s=0.05)
    rig.sandboxes.stopped = [None, None, by]
    result = await asyncio.wait_for(rig.runner.run(spec(checks=["true"])), 10)
    assert result.status is TaskStatus.failed
    assert result.error is not None and result.error.code == code and says in result.error.message
    assert rig.sandboxes.alive == set()
    assert "log of" in (tmp_path / "runs" / result.task_id / "sandbox.log").read_text(), "kept before the sandbox went"


async def test_a_lost_connection_is_explained_by_the_sandbox_that_ended(tmp_path: Path) -> None:
    """The connection breaks before the watch looks again, and Kubernetes notes why a moment later."""
    lost = Script(start_error=AgentError("workspace_failed", "The connection was lost."))
    rig = make_rig(tmp_path, lost, explain_after_s=(0.0, 0.01, 0.01))
    rig.sandboxes.stopped = [None, "memory"]
    result = await asyncio.wait_for(rig.runner.run(spec()), 10)
    assert result.error is not None and result.error.code == "sandbox_memory_limit"


async def test_a_failure_with_its_sandbox_still_there_keeps_its_own_reason(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(act=write_hello), explain_after_s=(0.0, 0.01))
    result = await asyncio.wait_for(rig.runner.run(spec(checks=["false"])), 10)
    assert result.error is not None and result.error.code == "checks_failed"


async def test_normal_disk_use_changes_nothing_and_the_watch_ends_with_the_run(tmp_path: Path) -> None:
    before = asyncio.all_tasks()
    rig = make_rig(tmp_path, Script(act=write_hello), disk_check_s=0.01)
    rig.sandboxes.disk = [DiskUse(2 * GB, cache=1 * GB)]
    result = await rig.runner.run(spec(checks=["sleep 0.2"]))
    assert result.status is TaskStatus.succeeded
    assert asyncio.all_tasks() == before
    assert rig.sandboxes.dropped_caches == []


async def test_a_package_cache_that_grew_too_big_is_dropped_after_the_run(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(act=write_hello), disk_check_s=0.01)
    rig.sandboxes.disk = [DiskUse(1 * GB, cache=11 * GB)]
    repo = GitHubRepoSource(repository="acme/app", user_id="u1", connection_id="c1")
    result = await rig.runner.run(spec(repo=repo, checks=["sleep 0.2"]))
    assert result.status is TaskStatus.succeeded
    assert rig.sandboxes.dropped_caches == [rig.sandboxes.specs[0].cache_volume]
    assert rig.sandboxes.dropped_caches[0] is not None


# ------------------------------------------------------------------------------------------------------- warm pool


@pytest.mark.parametrize(
    "changes",
    [
        {"sandbox_provider": "kubernetes"},
        {"package_cache": False, "model_proxy": True},
        {"package_cache": False, "sandbox_network": "allowlist", "sandbox_block": ["203.0.113.7"]},
    ],
)
async def test_a_task_gets_the_sandbox_that_waits_for_it(tmp_path: Path, changes: dict[str, object]) -> None:
    """The pool once held a sandbox no task asked for (another environment, no way to the model proxy): it cost memory
    and never saved a start."""
    settings = Settings.model_validate({"warm_pool_size": 1, **changes})
    rig = make_rig(tmp_path, Script(act=write_hello), settings=settings)
    profile = ProfileStore(tmp_path / "profiles").get("test")
    waits = pool_spec(settings, profile)
    assert waits is not None
    inner = PoolSandboxes()
    async with WarmPoolProvider(inner, 1, spec=waits) as pool:
        for _ in range(200):
            if pool.ready_ids:
                break
            await asyncio.sleep(0.01)
        (waiting,) = pool.ready_ids
        rig.runner._sandboxes = pool  # pyright: ignore[reportPrivateUsage]
        repo = GitHubRepoSource(repository="acme/app", user_id="u1", connection_id="c1")
        result = await rig.runner.run(spec(repo=repo))
        assert result.status is TaskStatus.succeeded
        assert waiting in inner.destroyed, "the task ran in the sandbox that waited"


def test_no_pool_where_every_task_brings_a_cache_volume() -> None:
    profile = ProfileStore(Path(__file__).resolve().parents[3] / "profiles").get("mock")
    assert pool_spec(Settings(warm_pool_size=2), profile) is None
    assert pool_spec(Settings(package_cache=False), profile) is None
