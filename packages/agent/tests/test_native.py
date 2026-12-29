"""Native CLI agents (D-42): the login copy, the Codex session (with a scripted Codex), and the engines."""

from __future__ import annotations

import base64
import json
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from codefactory.agent.native import (
    NATIVE_NOTE,
    HostCliLogins,
    NativeCodexSession,
    Scrubber,
    StagedLogin,
    jwt_expiry,
    map_codex_event,
)
from codefactory.agent.native_engine import NativeEngine, ProfileEngines
from codefactory.agent.testing import LocalAgentWorkspace
from codefactory.agent.types import AgentEvent, OpenedAgent, OutcomeKind
from codefactory.contracts import AgentProfile, Limits, SandboxHandle, TaskEventKind
from codefactory.core import AgentError, ConfigError

FAKE = Path(__file__).with_name("fake_codex.py")


def jwt(exp: float) -> str:
    def part(value: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    return f"{part({'alg': 'RS256'})}.{part({'exp': int(exp), 'sub': 'user'})}.{'s' * 86}"


ACCESS = jwt(time.time() + 5 * 3600)
REFRESH = "rt_" + "r" * 80
ID_TOKEN = jwt(time.time() - 3600) + "id"


def write_auth(home: Path, access: str = ACCESS) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    auth = {
        "auth_mode": "chatgpt",
        "OPENAI_API_KEY": None,
        "tokens": {"id_token": ID_TOKEN, "access_token": access, "refresh_token": REFRESH, "account_id": "acct-1"},
        "last_refresh": "2026-12-15T17:41:13Z",
    }
    (home / "auth.json").write_text(json.dumps(auth))
    return home


# --------------------------------------------------------------------------------------------- the login


async def test_the_copy_has_no_refresh_token_and_nothing_else_from_the_cli_home(tmp_path: Path) -> None:
    home = write_auth(tmp_path / "codex")
    (home / "history.jsonl").write_text("secret history")
    login = await HostCliLogins(codex_home=home).login("codex", needed_s=2400)

    assert list(login.files) == ["auth.json"], "only the login, never history, config or memories"
    copied = json.loads(login.files["auth.json"])
    assert copied["tokens"]["refresh_token"] == "", "the copy can never renew (rotate) this machine's login"
    assert copied["tokens"]["access_token"] == ACCESS and copied["tokens"]["account_id"] == "acct-1"
    assert copied["last_refresh"] != "2026-12-15T17:41:13Z", "marked fresh, so the CLI does not try to renew it"
    assert set(login.secrets) == {ACCESS, ID_TOKEN, REFRESH}
    assert REFRESH not in repr(login) and ACCESS not in repr(login)
    assert json.loads((home / "auth.json").read_text())["tokens"]["refresh_token"] == REFRESH, "the original is kept"


async def test_a_login_that_lapses_before_the_task_could_end_is_refused(tmp_path: Path) -> None:
    home = write_auth(tmp_path / "codex", access=jwt(time.time() + 20 * 60))
    with pytest.raises(AgentError) as caught:
        await HostCliLogins(codex_home=home).login("codex", needed_s=2400)
    assert caught.value.code == "native_login_expiring"
    assert "expires in" in str(caught.value)


async def test_no_login_is_refused(tmp_path: Path) -> None:
    with pytest.raises(AgentError) as caught:
        await HostCliLogins(codex_home=tmp_path / "none").login("codex", needed_s=60)
    assert caught.value.code == "native_not_logged_in"
    with pytest.raises(ConfigError):
        await HostCliLogins(codex_home=tmp_path).login("claude", needed_s=60)


def test_jwt_expiry_and_scrubbing() -> None:
    assert jwt_expiry(jwt(1234)) == 1234
    assert jwt_expiry("not-a-jwt") is None
    scrub = Scrubber((ACCESS, REFRESH))
    assert scrub.text(f"a {ACCESS} b {REFRESH[-32:]}") == "a [redacted] b [redacted]"
    assert scrub.value({"x": [f"t={ACCESS}"]}) == {"x": ["t=[redacted]"]}


def test_the_exec_wrapper_is_neither_a_step_nor_an_event() -> None:
    """Codex reports each command twice (the command, and a tool_call named exec): counted once, shown once."""
    from codefactory.agent.native import is_step

    wrapper = {"type": "tool_call", "tool": "exec"}
    assert not is_step(wrapper) and map_codex_event({"type": "item.completed", "item": wrapper}) == []
    assert is_step({"type": "command_execution"}) and is_step({"type": "tool_call", "tool": "view_image"})


def test_codex_events_map_to_task_events() -> None:
    started = map_codex_event({"type": "item.started", "item": {"type": "command_execution", "command": "ls"}})
    assert [(m.kind, m.summary) for m in started] == [(TaskEventKind.command, "ls")]
    done = map_codex_event(
        {"type": "item.completed", "item": {"type": "command_execution", "aggregated_output": "a\nb\n", "exit_code": 2}}
    )
    assert done[0].kind is TaskEventKind.command_output and done[0].summary == "exit 2 · b"
    edits = map_codex_event(
        {"type": "item.completed", "item": {"type": "file_change", "changes": [{"path": "x.py", "kind": "update"}]}}
    )
    assert [(m.kind, m.summary) for m in edits] == [(TaskEventKind.file_edit, "edited x.py")]
    assert map_codex_event({"type": "turn.failed", "error": {"message": "boom"}})[0].kind is TaskEventKind.error
    assert map_codex_event({"type": "something.new"}) == []
    assert map_codex_event({"type": "item.completed", "item": "junk"}) == []


# --------------------------------------------------------------------------------------------- the session


class Rig:
    def __init__(self, tmp_path: Path, scenario: str, *, max_iterations: int = 30) -> None:
        self.ws = LocalAgentWorkspace(tmp_path / "sbx")
        self.shm = tmp_path / "shm"
        self.shm.mkdir()
        self.log = tmp_path / "fake.json"
        codex = tmp_path / "codex"
        codex.write_text(
            f'#!/bin/sh\nFAKE_CODEX_SCENARIO={scenario} FAKE_CODEX_LOG={self.log} exec {sys.executable} {FAKE} "$@"\n'
        )
        codex.chmod(0o755)
        auth = {"tokens": {"access_token": ACCESS, "id_token": ID_TOKEN, "refresh_token": ""}}
        self.session = NativeCodexSession(
            workspace=self.ws,
            login=StagedLogin(files={"auth.json": json.dumps(auth).encode()}, secrets=(ACCESS, ID_TOKEN, REFRESH)),
            model="gpt-6-luna",
            effort="medium",
            limits=Limits(max_iterations=max_iterations, max_budget_usd=5, max_wall_seconds=600),
            codex=str(codex),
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


async def test_a_run_reports_its_steps_and_leaves_no_login_behind(tmp_path: Path) -> None:
    rig = Rig(tmp_path, "ok")
    outcome, events = await rig.run()

    assert outcome.kind is OutcomeKind.finished, outcome.error
    assert outcome.summary == "Created hello.txt."
    assert (outcome.model, outcome.iterations, outcome.prompt_tokens, outcome.completion_tokens) == (
        "gpt-6-luna", 2, 1200, 80
    )  # fmt: skip
    assert outcome.cost_usd is None
    kinds = [e.kind for e in events]
    assert kinds == [
        TaskEventKind.command, TaskEventKind.command_output, TaskEventKind.file_edit, TaskEventKind.agent_message
    ]  # fmt: skip
    seen = rig.seen()
    assert seen["login_removed_while_running"] is True, "the login file goes as soon as the CLI has started"
    assert seen["auth"]["tokens"]["refresh_token"] == ""
    assert (seen["home_mode"], seen["auth_mode"]) == ("0o700", "0o600")
    assert "apps = false" in seen["config"] and "memories = false" in seen["config"]
    assert NATIVE_NOTE in seen["prompt"] and "Add a hello file" in seen["prompt"]
    assert seen["argv"][:2] == ["exec", "--json"] and "gpt-6-luna" in seen["argv"] and "medium" in seen["argv"]
    assert list(rig.shm.iterdir()) == [], "the CLI's folder (login, logs, events) is gone"
    dumped = json.dumps([(e.summary, e.data, e.raw) for e in events])
    assert ACCESS not in dumped and ACCESS[-32:] not in dumped, "the login never reaches an event"


async def test_a_login_written_into_the_repository_stops_delivery(tmp_path: Path) -> None:
    rig = Rig(tmp_path, "leak")
    outcome, _ = await rig.run()
    assert outcome.kind is OutcomeKind.error
    assert outcome.error is not None and outcome.error.code == "native_login_leaked"
    assert list(rig.shm.iterdir()) == []


@pytest.mark.parametrize(
    ("scenario", "code"), [("usage_limit", "model_quota"), ("not_logged_in", "native_login_failed")]
)
async def test_codex_failures_say_why(tmp_path: Path, scenario: str, code: str) -> None:
    rig = Rig(tmp_path, scenario)
    outcome, _ = await rig.run()
    assert outcome.kind is OutcomeKind.error
    assert outcome.error is not None and outcome.error.code == code
    assert list(rig.shm.iterdir()) == []


async def test_the_step_limit_stops_codex(tmp_path: Path) -> None:
    rig = Rig(tmp_path, "loop", max_iterations=3)
    outcome, _ = await rig.run()
    assert outcome.kind is OutcomeKind.max_iterations
    assert list(rig.shm.iterdir()) == []


async def test_events_without_end_stop_codex(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The event file is in the sandbox: a command of the agent can write to it for ever."""
    monkeypatch.setattr("codefactory.agent.native.MAX_EVENTS_PER_RUN", 5)
    rig = Rig(tmp_path, "loop", max_iterations=100_000)
    outcome, events = await rig.run()
    assert outcome.kind is OutcomeKind.max_iterations
    assert len(events) <= 10
    assert list(rig.shm.iterdir()) == []


async def test_a_line_no_parser_can_read_does_not_end_the_run(tmp_path: Path) -> None:
    """Anything in the sandbox can write to the event file: a line of brackets was an internal error."""
    rig = Rig(tmp_path, "ok")
    for line in ("[" * 300_000, '{"type": "x", "a": ' * 3_000, '{"type": %s}' % ("9" * 5_000)):
        await rig.session._take(line)  # pyright: ignore[reportPrivateUsage]


async def test_cancel_stops_codex_and_removes_the_login(tmp_path: Path) -> None:
    rig = Rig(tmp_path, "hang")
    await rig.session.start(prompt="Wait")
    for _ in range(100):
        if rig.log.exists():
            break
        await asyncio_sleep(0.05)
    await rig.session.cancel()
    outcome = await rig.session.wait()
    await rig.session.close()
    assert outcome.kind is OutcomeKind.cancelled
    assert list(rig.shm.iterdir()) == []


async def asyncio_sleep(seconds: float) -> None:
    import asyncio

    await asyncio.sleep(seconds)


# --------------------------------------------------------------------------------------------- the engines


def profile(**kw: Any) -> AgentProfile:
    base: dict[str, Any] = {"name": "codex-native", "model": {"model": "gpt-6-luna"}}
    base.update(kw)
    return AgentProfile.model_validate(base)


def handle() -> SandboxHandle:
    return SandboxHandle.model_validate(
        {
            "id": "s-1",
            "provider": "docker",
            "url": "http://127.0.0.1:1",
            "session_key": "k",
            "created_at": "2026-12-25T00:00:00Z",
            "expires_at": "2026-12-26T00:00:00Z",
        }
    )


async def test_the_native_engine_is_off_unless_turned_on(tmp_path: Path) -> None:
    engine = NativeEngine(enabled=False, logins=HostCliLogins(codex_home=write_auth(tmp_path / "codex")))
    native = profile(engine="native", native={"cli": "codex"})
    with pytest.raises(ConfigError) as caught:
        await engine.open(sandbox=handle(), profile=native, limits=Limits(), task_id="t", workdir="/workspace/project")
    assert caught.value.code == "native_logins_off"


async def test_profiles_go_to_their_engine(tmp_path: Path) -> None:
    ws = LocalAgentWorkspace(tmp_path / "sbx")

    async def workspaces(sandbox: SandboxHandle, workdir: str) -> LocalAgentWorkspace:
        return ws

    native = NativeEngine(
        enabled=True, logins=HostCliLogins(codex_home=write_auth(tmp_path / "codex")), workspaces=workspaces
    )

    class Beats:
        def __init__(self) -> None:
            self.opened: list[str] = []

        async def open(self, **kw: Any) -> OpenedAgent:
            self.opened.append(kw["profile"].name)
            raise RuntimeError("beats opened")

    beats = Beats()
    engines = ProfileEngines(beats=beats, native=native)
    opened = await engines.open(
        sandbox=handle(),
        profile=profile(engine="native", native={"cli": "codex", "effort": "high"}),
        limits=Limits(),
        task_id="t",
        workdir="/workspace/project",
    )
    assert isinstance(opened.session, NativeCodexSession) and opened.workspace is ws
    with pytest.raises(RuntimeError, match="beats opened"):
        await engines.open(sandbox=handle(), profile=profile(name="claude"), limits=Limits(), task_id="t", workdir="/w")
    assert beats.opened == ["claude"]


async def test_the_beats_engine_refuses_a_native_profile() -> None:
    """A native profile on the beats agent sent the CLI's model name to the model gateway; now it is refused."""
    from codefactory.agent.openhands_engine import OpenHandsEngine

    with pytest.raises(ConfigError) as caught:
        await OpenHandsEngine().open(
            sandbox=handle(),
            profile=profile(engine="native", native={"cli": "codex"}),
            limits=Limits(),
            task_id="t",
            workdir="/workspace/project",
        )
    assert caught.value.code == "wrong_engine"
