"""Claude Code as the whole agent (D-104), with a scripted Claude Code."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from codefactory.agent.native_claude import CLAUDE_NOTE, NativeClaudeSession, claude_login
from codefactory.agent.native_engine import NativeEngine
from codefactory.agent.testing import LocalAgentWorkspace
from codefactory.agent.types import AgentEvent, OutcomeKind
from codefactory.contracts import AgentProfile, Limits, SandboxHandle, TaskEventKind
from codefactory.core import ConfigError

FAKE = Path(__file__).with_name("fake_claude.py")
PASS = "sk-cf-" + "p" * 43


class Rig:
    def __init__(self, tmp_path: Path, scenario: str, *, auth: str = "api_key", max_iterations: int = 30) -> None:
        self.ws = LocalAgentWorkspace(tmp_path / "sbx")
        subprocess.run(["git", "init", "-q"], cwd=self.ws.local_path(self.ws.workdir), check=True)  # noqa: S607
        self.shm = tmp_path / "shm"
        self.shm.mkdir()
        self.log = tmp_path / "fake.json"
        program = tmp_path / "claude"
        program.write_text(
            f'#!/bin/sh\nFAKE_CLAUDE_SCENARIO={scenario} FAKE_CLAUDE_LOG={self.log} exec {sys.executable} {FAKE} "$@"\n'
        )
        program.chmod(0o755)
        self.session = NativeClaudeSession(
            workspace=self.ws,
            login=claude_login(base_url="http://h:1", pass_token=PASS, auth=auth, model="claude-sonnet-5-6"),
            model="claude-sonnet-5-6",
            effort="medium",
            limits=Limits(max_iterations=max_iterations, max_budget_usd=5, max_wall_seconds=600),
            claude=str(program),
            home_root=str(self.shm),
            poll_s=0.05,
        )

    async def run(self) -> tuple[Any, list[AgentEvent]]:
        await self.session.start(prompt="Add a hello file")
        events = [e async for e in self.session.events()]
        outcome = await self.session.wait()
        await self.session.close()
        return outcome, events

    def seen(self) -> dict[str, Any]:
        return json.loads(self.log.read_text())


@pytest.mark.parametrize(
    ("auth", "variable", "other"),
    [
        ("api_key", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"),
        ("subscription", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"),
    ],
)
async def test_a_run_gets_the_pass_and_reports_its_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth: str, variable: str, other: str
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    rig = Rig(tmp_path, "ok", auth=auth)
    outcome, events = await rig.run()

    assert outcome.kind is OutcomeKind.finished, outcome.error
    assert (outcome.summary, outcome.iterations) == ("Created hello.txt.", 2)
    assert (outcome.prompt_tokens, outcome.completion_tokens) == (1200, 80)
    assert [e.kind for e in events] == [
        TaskEventKind.command, TaskEventKind.command_output, TaskEventKind.file_edit, TaskEventKind.agent_message
    ]  # fmt: skip
    seen = rig.seen()
    assert seen["env"][variable] == PASS and other not in seen["env"]
    assert seen["env"]["ANTHROPIC_BASE_URL"] == "http://h:1"
    assert seen["pass_file_left"] is False, "the file with the pass is gone before Claude Code starts"
    assert CLAUDE_NOTE in seen["prompt"] and "Add a hello file" in seen["prompt"]
    argv = seen["argv"]
    assert argv[argv.index("--setting-sources") + 1] == "user", "nothing the repository ships configures it"
    assert "--strict-mcp-config" in argv and "claude-sonnet-5-6" in argv
    assert list(rig.shm.iterdir()) == []
    assert PASS not in json.dumps([(e.summary, e.data, e.raw) for e in events])


@pytest.mark.parametrize(
    ("scenario", "code"),
    [("budget", "max_budget"), ("bad_key", "native_login_failed"), ("limit", "model_quota")],
)
async def test_failures_say_why(tmp_path: Path, scenario: str, code: str) -> None:
    rig = Rig(tmp_path, scenario)
    outcome, _ = await rig.run()
    assert outcome.kind is OutcomeKind.error
    assert outcome.error is not None and outcome.error.code == code
    assert list(rig.shm.iterdir()) == []


async def test_the_step_limit_stops_it(tmp_path: Path) -> None:
    rig = Rig(tmp_path, "loop", max_iterations=3)
    outcome, _ = await rig.run()
    assert outcome.kind is OutcomeKind.max_iterations
    assert list(rig.shm.iterdir()) == []


async def test_without_a_computer_that_holds_the_credential_it_does_not_start() -> None:
    engine = NativeEngine(enabled=True)
    profile = AgentProfile.model_validate(
        {"name": "c", "model": {"model": "claude-sonnet-5-6"}, "engine": "native", "native": {"cli": "claude"}}
    )
    sandbox = SandboxHandle.model_construct(id="s", provider="docker", root="/w")
    with pytest.raises(ConfigError) as refused:
        await engine.open(sandbox=sandbox, profile=profile, limits=Limits(), task_id="t", workdir="/w")
    assert refused.value.code == "claude_needs_your_computer"
