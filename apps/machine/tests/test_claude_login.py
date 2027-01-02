"""Claude with this computer's own login as a task's model (D-102): what the sandbox gets, and what it does not."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import cast

import httpx
import pytest

from codefactory.contracts import AgentProfile, ModelRef
from codefactory.core import ConfigError, Settings
from codefactory.machine import claude
from codefactory.machine.claude import ClaudeModelAccess, agent_environment, uses_claude

TASK = "01a2be15-0846-72f1-9734-b0f3bbe01729"
MODEL = ModelRef(model="acp-opus", base_url_env="CF_ACP_BRIDGE_URL", api_key_env="CF_ACP_BRIDGE_KEY")
FAKE_AGENT = Path(__file__).parents[3] / "packages" / "acpmodel" / "tests" / "fake_acp_agent.py"


def _found(path: str | None) -> Callable[[str], str | None]:
    def which(_name: str) -> str | None:
        return path

    return which


def _every_address(_settings: Settings) -> str:
    return "0.0.0.0:8790"


def test_only_a_claude_over_acp_profile_uses_the_login() -> None:
    assert uses_claude(AgentProfile(name="claude-acp", model=MODEL))
    for other in (
        MODEL.model_copy(update={"api_key_env": "CF_VIZHI_API_KEY"}),
        MODEL.model_copy(update={"model": "gpt-6-luna"}),
    ):
        assert not uses_claude(AgentProfile(name="p", model=other))


def test_the_agent_gets_none_of_the_users_other_variables() -> None:
    env = agent_environment({"PATH": "/bin", "HOME": "/h", "GITHUB_TOKEN": "x", "AWS_SECRET_ACCESS_KEY": "y"})
    assert env == {"PATH": "/bin", "HOME": "/h"}


def test_it_never_listens_on_every_address(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shutil.which", _found("/usr/bin/npx"))
    monkeypatch.setattr(claude, "proxy_bind", _every_address)
    with pytest.raises(ConfigError) as refused:
        claude.bind_host()
    assert refused.value.code == "claude_no_private_address"


def test_without_node_it_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shutil.which", _found(None))
    with pytest.raises(ConfigError) as refused:
        claude.bind_host()
    assert refused.value.code == "claude_needs_node"


async def test_the_task_gets_its_own_token_and_everything_ends_with_it() -> None:
    access = ClaudeModelAccess(TASK, host="127.0.0.1", command=[sys.executable, str(FAKE_AGENT)])
    assert access.sandbox_target.startswith("host.docker.internal:")
    port = access.sandbox_target.rpartition(":")[2]
    url = f"http://127.0.0.1:{port}/v1/chat/completions"
    body = {"model": "acp-opus", "messages": [{"role": "user", "content": "hello"}]}
    grant = await access.grant(task_id=TASK, owner="u", model=MODEL, budget_usd=1.0)
    try:
        assert grant.base_url.startswith(f"http://{access.sandbox_target}")
        token = grant.api_key.get_secret_value()
        async with httpx.AsyncClient(trust_env=False) as client:
            assert (await client.post(url, json=body)).status_code == 401
            bearer = {"Authorization": f"Bearer {token}"}
            answered = await client.post(url, json=body, headers=bearer)
            assert answered.status_code == 200, answered.text
            assert cast(dict[str, object], answered.json())["choices"]
            other = await client.post(url, json=body | {"model": "acp-sonnet"}, headers=bearer)
            assert other.status_code >= 400
    finally:
        await access.revoke(TASK)
    async with httpx.AsyncClient(trust_env=False) as client:
        with pytest.raises(httpx.ConnectError):
            await client.post(url, json=body)


async def test_another_tasks_grant_is_refused() -> None:
    access = ClaudeModelAccess(TASK, host="127.0.0.1")
    with pytest.raises(ConfigError):
        await access.grant(task_id="other", owner="u", model=MODEL, budget_usd=None)


def _fake_npm(folder: Path, *, works: bool) -> str:
    npm = folder / "npm"
    install = f"mkdir -p {claude.BRIDGE_ENTRY.parent} && echo ok > {claude.BRIDGE_ENTRY}" if works else "exit 1"
    npm.write_text(f'#!/bin/sh\necho "$@ token=$SECRET_TOKEN" >> {folder}/asked\n{install}\n')
    npm.chmod(0o755)
    return str(npm)


async def test_the_bridge_is_installed_once_from_the_lock_file_without_scripts(tmp_path: Path) -> None:
    npm = _fake_npm(tmp_path, works=True)
    env = {"PATH": "/usr/bin:/bin", "SECRET_TOKEN": "x"}
    first = await claude.bridge_command(tmp_path / "home", env, npm=npm)
    assert first == await claude.bridge_command(tmp_path / "home", env, npm=npm)
    assert first[0] == "node" and Path(first[1]).is_file()  # noqa: ASYNC240
    assert (tmp_path / "asked").read_text() == "ci --ignore-scripts --omit=dev --no-audit --no-fund token=\n"
    assert (Path(first[1]).parents[4] / "package-lock.json").is_file()


async def test_a_failed_install_leaves_nothing_that_looks_installed(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as refused:
        await claude.bridge_command(tmp_path / "home", {"PATH": "/usr/bin:/bin"}, npm=_fake_npm(tmp_path, works=False))
    assert refused.value.code == "claude_not_installed"
    assert list((tmp_path / "home" / "claude-bridge").iterdir()) == []


def test_the_lock_file_fixes_every_package_with_a_checksum() -> None:
    lock = json.loads((claude.BRIDGE_FILES / "package-lock.json").read_text())
    packages = {name: entry for name, entry in lock["packages"].items() if name}
    assert packages and all(entry["integrity"].startswith("sha512-") for entry in packages.values())
    assert all(entry["resolved"].startswith("https://registry.npmjs.org/") for entry in packages.values())
    assert not any(entry.get("hasInstallScript") for entry in packages.values())


async def test_an_install_that_is_cancelled_does_not_leave_npm_running(tmp_path: Path) -> None:
    npm = tmp_path / "npm"
    npm.write_text(f"#!/bin/sh\necho $$ > {tmp_path}/pid\nexec sleep 30\n")
    npm.chmod(0o755)
    install = asyncio.create_task(claude.bridge_command(tmp_path / "home", {"PATH": "/usr/bin:/bin"}, npm=str(npm)))
    async with asyncio.timeout(10):
        while not (tmp_path / "pid").is_file() or not (tmp_path / "pid").read_text().strip():  # noqa: ASYNC110
            await asyncio.sleep(0.05)
    pid = int((tmp_path / "pid").read_text())
    install.cancel()
    with pytest.raises(asyncio.CancelledError):
        await install
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
