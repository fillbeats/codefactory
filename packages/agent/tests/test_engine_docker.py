"""The real OpenHandsEngine against the real agent-server image, with a scripted model (no Vizhi needed).

Run with `make test-docker`. Starts its own container with the hardening the brief requires (WS-2 owns the real
sandbox provider; this test only needs a reachable agent-server).
"""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from codefactory.agent import ANSWER_WRAP_UP
from codefactory.agent import llm as llm_mod
from codefactory.agent import mock_model as mock_llm
from codefactory.agent.openhands_engine import OpenHandsEngine
from codefactory.agent.types import AgentEvent, AgentSession, OpenedAgent, OutcomeKind
from codefactory.contracts import AgentProfile, Limits, ModelRef, SandboxHandle, TaskEventKind

pytestmark = pytest.mark.docker

VERSION_FILE = Path(__file__).resolve().parents[3] / "sandbox-image" / "VERSION"


def _image() -> str:
    values = dict(
        line.split("=", 1) for line in VERSION_FILE.read_text().splitlines() if "=" in line and not line.startswith("#")
    )
    return f"ghcr.io/openhands/agent-server:{values['AGENT_SERVER_VERSION'].strip()}-python"


@pytest.fixture(scope="module")
def mock_port() -> Iterator[int]:
    server, port = mock_llm.start()
    yield port
    server.shutdown()


@pytest.fixture
def sandbox() -> Iterator[SandboxHandle]:
    import docker  # only this test file needs it; the agent package itself never imports docker

    client = docker.from_env()
    key = secrets.token_urlsafe(32)
    container = client.containers.run(
        _image(),
        command=["--host", "0.0.0.0", "--port", "8000"],  # noqa: S104 - inside the container
        detach=True,
        environment={"SESSION_API_KEY": key},
        ports={"8000/tcp": ("127.0.0.1", 0)},  # 0 = Docker picks a free port
        mem_limit="4g",
        pids_limit=1024,
        security_opt=["no-new-privileges"],
        cap_drop=["ALL"],
        labels={"codefactory.managed": "true", "codefactory.owner": "test-agent-engine"},
        extra_hosts={"host.docker.internal": "host-gateway"},
    )
    try:
        container.reload()
        port = container.attrs["NetworkSettings"]["Ports"]["8000/tcp"][0]["HostPort"]
        url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{url}/ready", timeout=2).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.5)
        else:
            pytest.fail("agent-server did not become ready:\n" + container.logs(tail=40).decode(errors="replace"))
        now = datetime.now(UTC)
        yield SandboxHandle(
            id=str(container.id),
            provider="test",
            url=url,
            session_key=SecretStr(key),
            created_at=now,
            expires_at=now + timedelta(hours=1),
        )
    finally:
        container.remove(force=True)


def profile(monkeypatch: pytest.MonkeyPatch, port: int) -> AgentProfile:
    monkeypatch.setenv("CF_TEST_MOCK_URL", f"http://host.docker.internal:{port}")
    monkeypatch.setenv("CF_TEST_MOCK_KEY", "mock-key")
    return AgentProfile(
        name="mock", model=ModelRef(model="mock-coder", base_url_env="CF_TEST_MOCK_URL", api_key_env="CF_TEST_MOCK_KEY")
    )


async def _open(sandbox: SandboxHandle, prof: AgentProfile, script: str, *, max_iterations: int = 10) -> OpenedAgent:
    opened = await OpenHandsEngine().open(
        sandbox=sandbox,
        profile=prof,
        limits=Limits(max_iterations=max_iterations, max_wall_seconds=120),
        task_id=script,
        workdir="/workspace/project",
    )
    r = await opened.workspace.execute(
        "git init -q && echo '# t' > README.md && git add -A && git -c user.name=t -c user.email=t@t commit -qm base"
    )
    assert r.exit_code == 0, r.stderr
    return opened


async def test_finishes_and_changes_files(
    sandbox: SandboxHandle, mock_port: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = await _open(sandbox, profile(monkeypatch, mock_port), "basic")
    s = opened.session
    await s.start(prompt="Add HELLO.md")

    async def events() -> list[AgentEvent]:
        return [e async for e in s.events()]

    evs, outcome = await asyncio.wait_for(asyncio.gather(events(), s.wait()), 120)
    await s.close()
    assert outcome.kind is OutcomeKind.finished, outcome
    assert outcome.summary and "HELLO.md" in outcome.summary
    assert outcome.iterations == 3
    assert outcome.prompt_tokens and outcome.prompt_tokens > 0
    assert [e.kind for e in evs].count(TaskEventKind.command) == 2
    diff = await opened.workspace.execute("git status --short")
    assert "HELLO.md" in diff.stdout
    sent = [r for r in mock_llm.REQUESTS if r["tool_names"]]
    assert sent and all("task-basic" in str(r["headers"].get("x-vizhi-tags", "")) for r in sent)  # type: ignore[union-attr]


async def test_cancel_stops_a_running_command_quickly(
    sandbox: SandboxHandle, mock_port: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = await _open(sandbox, profile(monkeypatch, mock_port), "slow")
    s = opened.session
    await s.start(prompt="run the slow thing")
    drain = asyncio.create_task(_drain(s))
    await asyncio.sleep(6)  # the scripted model has started `sleep 60`
    started = time.monotonic()
    await s.cancel()
    outcome = await asyncio.wait_for(s.wait(), 30)
    assert time.monotonic() - started < 10
    assert outcome.kind is OutcomeKind.cancelled
    await s.close()
    await asyncio.wait_for(drain, 10)
    ps = await opened.workspace.execute("ps aux | grep -c '[s]leep 60' || true")
    assert ps.stdout.strip() == "0"


async def _drain(s: AgentSession) -> None:
    async for _ in s.events():
        pass


async def _play(s: AgentSession, prompt: str, wrap_up: str | None = None) -> tuple[list[AgentEvent], object]:
    await s.start(prompt=prompt, wrap_up=wrap_up)

    async def events() -> list[AgentEvent]:
        return [e async for e in s.events()]

    evs, outcome = await asyncio.wait_for(asyncio.gather(events(), s.wait()), 150)
    await s.close()
    return evs, outcome


async def test_a_plain_reply_ends_the_run_and_is_the_answer(
    sandbox: SandboxHandle, mock_port: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = await _open(sandbox, profile(monkeypatch, mock_port), "reply")
    _, outcome = await _play(opened.session, "Summarize the repository.")
    assert getattr(outcome, "kind", None) is OutcomeKind.finished, outcome
    assert getattr(outcome, "summary", "") == "## Summary\nA tiny repository with a README."


async def test_the_step_limit_wrap_up_gets_an_answer(
    sandbox: SandboxHandle, mock_port: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = await _open(sandbox, profile(monkeypatch, mock_port), "wrapup", max_iterations=3)
    _, outcome = await _play(opened.session, "Summarize the repository.", wrap_up=ANSWER_WRAP_UP)
    assert getattr(outcome, "kind", None) is OutcomeKind.finished, outcome
    assert getattr(outcome, "summary", "") == "Wrapped-up answer."


async def test_the_condenser_summarizes_older_steps(
    sandbox: SandboxHandle, mock_port: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(llm_mod, "CONDENSE_AT_EVENTS", 12)
    mock_llm.REQUESTS.clear()
    opened = await _open(sandbox, profile(monkeypatch, mock_port), "loop", max_iterations=16)
    evs, outcome = await _play(opened.session, "Keep going.")
    assert getattr(outcome, "kind", None) is OutcomeKind.max_iterations, outcome
    assert any("Condensed earlier steps" in e.summary for e in evs)
    summaries = [r for r in mock_llm.REQUESTS if not r["tool_names"]]
    assert summaries, "the condenser asked the model for a summary"
    sizes = [int(str(r["n_messages"])) for r in mock_llm.REQUESTS if r["tool_names"]]
    assert max(sizes) < 2 * 16, sizes  # without condensing the last request would hold every step (~2 per step)


async def test_letters_across_the_servers_pieces_are_exact(sandbox: SandboxHandle) -> None:
    """The real agent-server decodes each 8 KB of a command's output by itself; ``read_exactly`` goes around that."""
    from codefactory.agent import read_exactly
    from codefactory.agent.native_engine import remote_workspace

    ws = await remote_workspace(sandbox, "/tmp")  # noqa: S108 - inside the container
    text = "விலை ₹1,200 — ─── ✓ 🙂\n" * 20_000
    await ws.upload(text.encode(), "/tmp/a.txt")  # noqa: S108
    plain = await ws.execute("cat a.txt")
    assert "\ufffd" in plain.stdout, "the server reads letters whole now: read_exactly is not needed any more"
    exact = await read_exactly(ws, "cat a.txt", max_bytes=5 * 1024 * 1024)
    assert exact.ok and exact.text() == (text, True)
    cut = await read_exactly(ws, "yes 0123456789", max_bytes=5 * 1024 * 1024, timeout_s=60)
    assert cut.ok and cut.cut and len(cut.data) == 5 * 1024 * 1024
    assert (await read_exactly(ws, "echo x; (exit 4)", max_bytes=10)).exit_code == 4


STUBBORN_CODEX = r"""#!/bin/sh
echo '{"type":"thread.started"}'
( trap '' TERM; while :; do echo x >> /tmp/work/child.txt; sleep 0.1; done ) &
n=0
while :; do
  n=$((n+1)); echo x >> /tmp/work/still.txt
  echo '{"type":"item.completed","item":{"id":"c'$n'","type":"command_execution","command":"true","exit_code":0}}'
  sleep 0.1
done
"""


async def test_a_native_cli_is_stopped_in_the_real_sandbox(sandbox: SandboxHandle) -> None:
    """The sandbox's shell is dash, which refused the way the CLI's process group was named: at the step limit only the
    shell around the CLI ended, and the CLI worked on beside the checks."""
    from codefactory.agent.native import NativeCodexSession, StagedLogin
    from codefactory.agent.native_engine import remote_workspace

    ws = await remote_workspace(sandbox, "/tmp/work")  # noqa: S108 - inside the container
    await ws.execute("mkdir -p /tmp/work && cd /tmp/work && git init -q", cwd="/")
    await ws.upload(STUBBORN_CODEX.encode(), "/tmp/codex")  # noqa: S108
    await ws.execute("chmod 755 /tmp/codex", cwd="/")
    session = NativeCodexSession(
        workspace=ws,
        login=StagedLogin(files={"auth.json": b"{}"}, secrets=("s" * 80,)),
        model="m",
        effort=None,
        limits=Limits(max_iterations=5, max_budget_usd=1, max_wall_seconds=60),
        codex="/tmp/codex",  # noqa: S108
        poll_s=0.2,
    )
    await session.start(prompt="Work on")
    outcome = await session.wait()
    await session.close()
    assert outcome.kind is OutcomeKind.max_iterations, outcome.error
    count = "cat /tmp/work/still.txt /tmp/work/child.txt | wc -c"
    first = (await ws.execute(count)).stdout
    await asyncio.sleep(1)
    assert int(first) > 5 and (await ws.execute(count)).stdout == first, "it still writes"
    assert (await ws.execute("ls /dev/shm")).stdout.strip() == ""
