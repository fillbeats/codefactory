"""Native CLI agents (D-42): the login copy, the Codex session (with a scripted Codex), and the engines."""

from __future__ import annotations

import asyncio
import base64
import json
import subprocess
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
from codefactory.agent.types import AgentEvent, AgentOutcome, CommandResult, OpenedAgent, OutcomeKind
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


@pytest.mark.parametrize(
    ("item", "kind", "summary"),
    [
        ({"type": "todo_list", "items": [{"completed": True}, {"completed": False}, "x"]}, "plan", "1 of 3 steps done"),
        ({"type": "todo_list", "items": None}, "plan", "0 of 0 steps done"),
        ({"type": "web_search", "query": "how to"}, "other", "used how to"),
        ({"type": "mcp_tool_call", "tool": "docs.find"}, "other", "used docs.find"),
        ({"type": "tool_call"}, "other", "used tool_call"),
        ({"type": "error", "message": "no more"}, "error", "no more"),
        ({"type": "error"}, "error", "Codex reported an error."),
        ({"type": "file_change", "changes": [{"path": "a", "kind": "delete"}]}, "file_edit", "deleted a"),
        ({"type": "file_change", "changes": [{"path": "a", "kind": ["odd"]}]}, "file_edit", "edited a"),
        ({"type": "command_execution", "status": "declined"}, "command_output", "declined"),
        ({"type": "command_execution", "exit_code": True, "aggregated_output": 5}, "command_output", "exit True · 5"),
    ],
)
def test_each_kind_of_item(item: dict[str, Any], kind: str, summary: str) -> None:
    mapped = map_codex_event({"type": "item.completed", "item": item})
    assert [(m.kind.value, m.summary) for m in mapped] == [(kind, summary)]


@pytest.mark.parametrize(
    "item",
    [
        {"type": "agent_message", "text": None},
        {"type": "agent_message", "text": "  "},
        {"type": "file_change", "changes": "all of them"},
        {"type": "file_change", "changes": [None, 3]},
        {"type": "reasoning", "text": "hm"},
        {"type": ["odd"]},
        {"type": None},
    ],
)
def test_items_that_say_nothing(item: dict[str, Any]) -> None:
    assert map_codex_event({"type": "item.completed", "item": item}) == []


@pytest.mark.parametrize("event", [{"type": ["odd"]}, {"type": {}, "item": []}, {}, {"type": "error", "error": 4}])
async def test_events_of_an_odd_shape_do_not_end_a_run(tmp_path: Path, event: dict[str, Any]) -> None:
    rig = Rig(tmp_path, "ok")
    await rig.session._take(json.dumps(event))  # pyright: ignore[reportPrivateUsage]


# --------------------------------------------------------------------------------------------- the session


class Rig:
    def __init__(self, tmp_path: Path, scenario: str, *, max_iterations: int = 30) -> None:
        self.ws = LocalAgentWorkspace(tmp_path / "sbx")
        self.folder = self.ws.local_path(self.ws.workdir)
        subprocess.run(["git", "init", "-q"], cwd=self.folder, check=True)  # noqa: S607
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
    await asyncio.sleep(seconds)


async def nothing_is_written_any_more(folder: Path) -> bool:
    before = [(folder / name).stat().st_size for name in ("still.txt", "child.txt")]
    await asyncio.sleep(0.4)
    return before == [(folder / name).stat().st_size for name in ("still.txt", "child.txt")]


@pytest.mark.parametrize("how", ["limit", "cancel", "close"])
async def test_codex_and_what_it_started_are_gone_when_the_run_has_ended(tmp_path: Path, how: str) -> None:
    """Only the shell around Codex was ended: Codex worked on, beside the checks. On a Mac it had no group of its own,
    and in the sandbox's shell the way we asked for the group was an error."""
    rig = Rig(tmp_path, "stubborn", max_iterations=5 if how == "limit" else 100_000)
    await rig.session.start(prompt="Work on")
    for _ in range(200):
        if (rig.folder / "child.txt").exists() and (rig.folder / "still.txt").exists():
            break
        await asyncio.sleep(0.05)
    if how == "cancel":
        await rig.session.cancel()
    if how == "close":
        await rig.session.close()
    outcome = await rig.session.wait()
    assert outcome.kind is (OutcomeKind.max_iterations if how == "limit" else OutcomeKind.cancelled)
    assert await nothing_is_written_any_more(rig.folder)
    assert list(rig.shm.iterdir()) == []
    await rig.session.close()


async def test_a_number_that_belongs_to_another_program_now_is_left_alone(tmp_path: Path) -> None:
    """Host mode: Codex has ended, and the system gave its number to a program of the user."""
    rig = Rig(tmp_path, "ok")
    theirs = await asyncio.create_subprocess_exec("sleep", "30", start_new_session=True)
    try:
        run = rig.session._run  # pyright: ignore[reportPrivateUsage]
        run.pid, run.began = str(theirs.pid), "Mon Jan  1 00:00:00 2024"
        await rig.session._stop_processes()  # pyright: ignore[reportPrivateUsage]
        await asyncio.sleep(0.2)
        assert theirs.returncode is None
        shown = await rig.ws.execute(f"LC_ALL=C ps -o lstart= -p {theirs.pid}")
        run.began = shown.stdout.strip()
        await rig.session._stop_processes()  # pyright: ignore[reportPrivateUsage]
        assert await asyncio.wait_for(theirs.wait(), 5) == -15
    finally:
        if theirs.returncode is None:
            theirs.kill()


@pytest.mark.parametrize("number", ["0", "1", "-1", "x", "", "12345678901"])
async def test_a_number_that_would_mean_every_program_is_never_used(tmp_path: Path, number: str) -> None:
    """``kill -- -1`` ends everything this user has open."""
    rig = Rig(tmp_path, "ok")

    async def execute(command: str, *, cwd: str | None = None, timeout_s: float = 600) -> CommandResult:
        assert "kill" not in command
        return CommandResult(exit_code=0, stdout=f"{number}\nMon\n", stderr="")

    rig.ws.execute = execute
    with pytest.MonkeyPatch.context() as patch, pytest.raises(AgentError) as caught:
        patch.setattr("codefactory.agent.native.asyncio.sleep", no_sleep)
        await rig.session.start(prompt="Go")
    assert caught.value.code == "native_start_failed"


async def no_sleep(seconds: float) -> None:
    return None


async def test_no_event_is_lost_to_letters_of_several_bytes(tmp_path: Path) -> None:
    rig = Rig(tmp_path, "letters", max_iterations=100)
    outcome, events = await rig.run()
    assert outcome.kind is OutcomeKind.finished, outcome.error
    assert outcome.iterations == 42
    outputs = [e for e in events if e.kind is TaskEventKind.command_output]
    assert len(outputs) == 41
    assert "\ufffd" not in json.dumps([e.raw for e in events], ensure_ascii=False)


@pytest.mark.parametrize("size", [1_000, 40_000, 299_999, 300_200])
async def test_a_line_longer_than_a_look_does_not_hide_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    """The run read the same beginning for ever, or ended without what came after it."""
    monkeypatch.setattr("codefactory.agent.native.READ_CAP_BYTES", size)
    rig = Rig(tmp_path, "long_line")
    outcome, events = await asyncio.wait_for(rig.run(), 60)
    assert outcome.kind is OutcomeKind.finished, outcome.error
    assert "exit 0 · short" in [e.summary for e in events] and outcome.summary == "Created hello.txt."


class Unsteady:
    """``execute`` that fails for some commands, some of the time."""

    def __init__(self, rig: Rig, match: str, answers: list[str]) -> None:
        self._inner, self._match, self.answers = rig.ws.execute, match, answers
        rig.ws.execute = self

    async def __call__(self, command: str, *, cwd: str | None = None, timeout_s: float = 600) -> CommandResult:
        if self._match in command and self.answers:
            how = self.answers.pop(0)
            if how == "raises":
                raise AgentError("sandbox_unreachable", "No connection.")
            if how == "gone":
                return CommandResult(exit_code=-1, stdout="", stderr="The sandbox did not start the command.")
            if how == "slow":
                return CommandResult(exit_code=None, stdout="", stderr="", timed_out=True)
            if how == "nonsense":
                return CommandResult(exit_code=0, stdout="₹", stderr="")
        return await self._inner(command, cwd=cwd, timeout_s=timeout_s)


async def test_a_short_break_in_the_connection_does_not_end_a_run(tmp_path: Path) -> None:
    rig = Rig(tmp_path, "ok")
    flaky = Unsteady(rig, "events.jsonl 2>/dev/null ||", ["gone", "slow", "raises", "nonsense", "gone"])
    outcome, _ = await rig.run()
    assert outcome.kind is OutcomeKind.finished, outcome.error
    assert flaky.answers == [] and list(rig.shm.iterdir()) == []


async def test_a_sandbox_that_stays_away_ends_the_run(tmp_path: Path) -> None:
    rig = Rig(tmp_path, "ok")
    Unsteady(rig, "events.jsonl 2>/dev/null ||", ["gone"] * 50)
    outcome, _ = await rig.run()
    assert outcome.kind is OutcomeKind.error
    assert outcome.error is not None and outcome.error.code == "native_poll_failed"
    assert list(rig.shm.iterdir()) == []


async def test_cancel_does_not_wait_for_a_sandbox_that_is_away(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = Rig(tmp_path, "hang")
    Unsteady(rig, "events.jsonl 2>/dev/null ||", ["gone"] * 50)
    monkeypatch.setattr(rig.session, "_poll_s", 60)
    await rig.session.start(prompt="Wait")
    await asyncio.sleep(0.3)
    await rig.session.cancel()
    outcome = await asyncio.wait_for(rig.session.wait(), 10)
    assert outcome.kind is OutcomeKind.cancelled


@pytest.mark.parametrize("how", ["gone", "slow", "raises"])
async def test_a_search_for_the_login_that_fails_stops_delivery(tmp_path: Path, how: str) -> None:
    """A search that ran out of time counted as one that found nothing."""
    rig = Rig(tmp_path, "leak")
    Unsteady(rig, "git grep", [how])
    outcome, _ = await rig.run()
    assert outcome.kind is OutcomeKind.error and outcome.error is not None
    assert outcome.error.code in ("native_leak_check_failed", "sandbox_unreachable")
    assert list(rig.shm.iterdir()) == []


async def test_the_login_is_searched_for_in_all_that_a_change_can_hold(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    outcome, _ = await Rig(tmp_path / "a", "leak_in_ignored").run()
    assert outcome.error is not None and outcome.error.code == "native_login_leaked"
    outcome, _ = await Rig(tmp_path / "b", "ignored_only").run()
    assert outcome.kind is OutcomeKind.finished, outcome.error


async def test_a_login_that_cannot_be_removed_at_first_is_removed(tmp_path: Path) -> None:
    rig = Rig(tmp_path, "ok")
    Unsteady(rig, "rm -rf", ["gone", "raises"])
    outcome, _ = await rig.run()
    assert outcome.kind is OutcomeKind.finished, outcome.error
    assert list(rig.shm.iterdir()) == []


async def test_a_login_that_stays_fails_the_run(tmp_path: Path) -> None:
    rig = Rig(tmp_path, "ok")
    Unsteady(rig, "rm -rf", ["gone", "slow", "raises"])
    outcome = await run_only(rig)
    assert outcome.error is not None and outcome.error.code == "native_login_cleanup_failed"
    await rig.session.close()
    assert list(rig.shm.iterdir()) == [], "closing tries once more"


async def run_only(rig: Rig) -> AgentOutcome:
    await rig.session.start(prompt="Go")
    return await rig.session.wait()


@pytest.mark.parametrize(
    ("match", "code"),
    [("mkdir -m 700", "native_setup_failed"), ("chmod 600", "native_setup_failed"), ("setsid", "native_start_failed")],
)
@pytest.mark.parametrize("how", ["gone", "slow"])
async def test_a_start_that_fails_leaves_nothing(tmp_path: Path, match: str, code: str, how: str) -> None:
    rig = Rig(tmp_path, "ok")
    Unsteady(rig, match, [how])
    with pytest.raises(AgentError) as caught:
        await rig.session.start(prompt="Go")
    assert caught.value.code == code
    assert list(rig.shm.iterdir()) == []


async def test_a_codex_that_is_not_there(tmp_path: Path) -> None:
    rig = Rig(tmp_path, "ok")
    (tmp_path / "codex").unlink()
    outcome, _ = await rig.run()
    assert outcome.error is not None and outcome.error.code == "native_cli_failed"
    assert "not found" in outcome.error.message or "No such file" in outcome.error.message


async def test_a_session_is_started_once(tmp_path: Path) -> None:
    rig = Rig(tmp_path, "ok")
    with pytest.raises(AgentError) as caught:
        await rig.session.wait()
    assert caught.value.code == "not_started"
    await run_only(rig)
    with pytest.raises(AgentError) as caught:
        await rig.session.start(prompt="Again")
    assert caught.value.code == "already_started"
    await rig.session.close()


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
