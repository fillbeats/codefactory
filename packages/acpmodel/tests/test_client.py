from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from codefactory.acpmodel.client import OPENCODE_AGENT, AcpClient, AcpError, ReplyLimits, agent_env, agent_kind

FAKE = Path(__file__).with_name("fake_acp_agent.py")


def entries(log: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in log.read_text().splitlines()]


async def test_a_session_has_no_tools_no_settings_no_mcp_and_the_given_system_prompt(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    env = {"PATH": "/usr/bin:/bin", "FAKE_ACP_LOG": str(log), "CLAUDECODE": "1", "ANTHROPIC_API_KEY": "x", "CF_K": "y"}
    client = AcpClient([sys.executable, str(FAKE)], env=env)
    try:
        session = await client.new_session(cwd=str(tmp_path), system_prompt="Be a model.", model="opus")
        outcome = await client.prompt(session, "one two three", timeout_s=10)
        second = await client.prompt(session, "four five", timeout_s=10)
    finally:
        await client.aclose()
    assert client.agent_info == {"name": "fake", "version": "1"}
    assert outcome.text == "three two one"
    assert (outcome.input_tokens, outcome.output_tokens, outcome.cached_read_tokens) == (3, 5, 7)
    assert outcome.cached_write_tokens == 11
    assert outcome.model == "fake-model"
    assert outcome.cost_usd == 0.25 and second.cost_usd == 0.25  # per prompt, not the session's running total
    logged = entries(log)
    assert logged[0]["env"] == {"ENABLE_CLAUDEAI_MCP_SERVERS": "false"}
    params = logged[1]["session_new"]
    assert isinstance(params, dict)
    assert params["systemPrompt"] == {"mode": "override", "content": [{"type": "text", "text": "Be a model."}]}
    assert params["mcpServers"] == []
    assert params["_meta"] == {
        "claudeCode": {"options": {"tools": [], "settingSources": [], "strictMcpConfig": True, "model": "opus"}}
    }


async def test_permission_requests_are_refused(tmp_path: Path) -> None:
    client = AcpClient([sys.executable, str(FAKE)], env={"PATH": "/usr/bin:/bin"})
    try:
        session = await client.new_session(cwd=str(tmp_path), system_prompt="x", model=None)
        outcome = await client.prompt(session, "ASK_PERMISSION", timeout_s=10)
    finally:
        await client.aclose()
    assert json.loads(outcome.text) == {"outcome": {"outcome": "cancelled"}}


async def test_a_crashed_agent_fails_the_prompt_and_restarts_on_the_next_session(tmp_path: Path) -> None:
    client = AcpClient([sys.executable, str(FAKE)], env={"PATH": "/usr/bin:/bin"})
    try:
        session = await client.new_session(cwd=str(tmp_path), system_prompt="x", model=None)
        with pytest.raises(AcpError):
            await client.prompt(session, "CRASH", timeout_s=10)
        assert not client.alive
        again = await client.new_session(cwd=str(tmp_path), system_prompt="x", model=None)
        assert (await client.prompt(again, "a b", timeout_s=10)).text == "b a"
    finally:
        await client.aclose()


def test_agent_env_strips_credentials_and_turns_off_connectors() -> None:
    env = agent_env({"HOME": "/h", "ANTHROPIC_API_KEY": "k", "CLAUDE_CODE_SESSION_ID": "s", "CF_VIZHI_API_KEY": "v"})
    assert env == {"HOME": "/h", "ENABLE_CLAUDEAI_MCP_SERVERS": "false"}


async def test_a_reply_past_its_limits_is_cancelled_and_kept_in_part(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    client = AcpClient([sys.executable, str(FAKE)], env={"PATH": "/usr/bin:/bin", "FAKE_ACP_LOG": str(log)})
    try:
        session = await client.new_session(cwd=str(tmp_path), system_prompt="x", model=None)
        words = " ".join(["</invoke>"] * 30)
        outcome = await client.prompt(session, words, timeout_s=10, limits=ReplyLimits(max_calls=3))
        normal = await client.prompt(session, "a b", timeout_s=10, limits=ReplyLimits(max_calls=3))
    finally:
        await client.aclose()
    assert outcome.cut_short and outcome.text.count("</invoke>") < 30
    assert any("cancel" in json.dumps(e) for e in entries(log))
    assert not normal.cut_short and normal.text == "b a"


async def test_a_reply_that_starts_writing_tool_results_itself_is_cancelled(tmp_path: Path) -> None:
    """Coding eval C11: after a tool call without tags the model wrote "[tool_result ...]" and went on inventing a
    whole session for 118 s (16,945 tokens). The reply is stopped at the fabricated result."""
    log = tmp_path / "log.jsonl"
    client = AcpClient([sys.executable, str(FAKE)], env={"PATH": "/usr/bin:/bin", "FAKE_ACP_LOG": str(log)})
    invented = "\n".join(f"invented line {i}" for i in range(400))
    reply = (
        'Exploring.\n\n{"name": "terminal", "arguments": {"command": "ls"}}\n[tool_result id=call_1 name=terminal]\n'
    )
    try:
        session = await client.new_session(cwd=str(tmp_path), system_prompt="x", model=None)
        outcome = await client.prompt(session, "ECHO:" + reply + invented, timeout_s=10, limits=ReplyLimits())
        inline = await client.prompt(session, "ECHO:a [tool_result in prose stays", timeout_s=10, limits=ReplyLimits())
    finally:
        await client.aclose()
    assert outcome.cut_short
    assert "invented line 50" not in outcome.text
    assert not inline.cut_short and inline.text == "a [tool_result in prose stays"


# ---------------------------------------------------------------------------------------------------- OpenCode

OPENCODE = Path(__file__).with_name("fake_opencode_agent.py")


def opencode_client(log: Path) -> AcpClient:
    env = {
        "PATH": "/usr/bin:/bin",
        "FAKE_ACP_LOG": str(log),
        "OPENCODE_CONFIG": "/home/me/.config/opencode/opencode.json",  # the user's own config: must not come in
        "OPENCODE_API_KEY": "zen-key",
        "CLAUDE_CODE_ENTRYPOINT": "x",
    }
    return AcpClient([sys.executable, str(OPENCODE)], env=env, kind="opencode")


def logged(log: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in log.read_text().splitlines()]


def test_the_agent_kind_comes_from_the_program() -> None:
    assert agent_kind(["opencode", "acp"]) == "opencode"
    assert agent_kind(["/usr/local/bin/opencode", "acp"]) == "opencode"
    assert agent_kind(["npx", "-y", "@agentclientprotocol/claude-agent-acp@0.119.0"]) == "claude"
    assert agent_kind(["/x/node_modules/.bin/claude-agent-acp"]) == "claude"


def test_opencode_is_started_locked_down_without_the_users_own_settings() -> None:
    env = agent_env(
        {"PATH": "/bin", "OPENCODE_CONFIG": "/u/oc.json", "OPENCODE_API_KEY": "k", "HOME": "/h"}, "opencode"
    )
    assert "OPENCODE_CONFIG" not in env and env["OPENCODE_API_KEY"] == "k"
    assert env["OPENCODE_DISABLE_PROJECT_CONFIG"] == env["OPENCODE_DISABLE_CLAUDE_CODE"] == "1"
    config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
    denied = {p["action"] for p in config["policies"] if p["effect"] == "deny" and p["resource"] == "*"}
    assert {"tool.use", "mcp.use", "skill.use", "plugin.use", "websearch.use"} <= denied
    assert config["permissions"] == [{"action": "*", "resource": "*", "effect": "deny"}]
    assert config["default_agent"] == OPENCODE_AGENT and OPENCODE_AGENT in config["agents"]
    assert "OPENCODE_CONFIG_CONTENT" not in agent_env({"PATH": "/bin"}, "claude")


async def test_an_opencode_session_uses_the_text_only_agent_the_model_and_the_system_prompt(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    client = opencode_client(log)
    try:
        session = await client.new_session(cwd=str(tmp_path), system_prompt="SYSTEM RULES", model="opencode/big-pickle")
        first = await client.prompt(session, "[user]\nFix it.", timeout_s=20)
        second = await client.prompt(session, "[tool_result id=1]\nok", timeout_s=20)
    finally:
        await client.aclose()
    assert first.text == "echo:[system]\nSYSTEM RULES\n\n[user]\nFix it."  # thoughts are not part of the reply
    assert second.text == "echo:[tool_result id=1]\nok"  # the system prompt only once
    assert first.cost_usd == 0.0 and first.input_tokens == 7
    entries = logged(log)
    env = entries[0]["env"]
    assert "OPENCODE_CONFIG" not in env and "CLAUDE_CODE_ENTRYPOINT" not in env and env["OPENCODE_API_KEY"] == "zen-key"
    assert next(e["session_new"] for e in entries if "session_new" in e) == {"cwd": str(tmp_path), "mcpServers": []}
    sets = [e["set"] for e in entries if "set" in e]
    assert sets == [{"sessionId": session, "configId": "model", "value": "opencode/big-pickle"}]  # mode is the default


async def test_an_unknown_opencode_model_is_a_clear_error(tmp_path: Path) -> None:
    client = opencode_client(tmp_path / "log.jsonl")
    try:
        with pytest.raises(AcpError, match=r"no model .opus.*opencode/big-pickle"):
            await client.new_session(cwd=str(tmp_path), system_prompt="x", model="opus")
    finally:
        await client.aclose()


async def test_a_tool_call_the_agent_starts_on_its_own_is_cancelled_and_fails(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    client = opencode_client(log)
    try:
        session = await client.new_session(cwd=str(tmp_path), system_prompt="x", model=None)
        with pytest.raises(AcpError, match=r"tool call of its own \(read\)"):
            await client.prompt(session, "USE_TOOL please", timeout_s=20)
    finally:
        await client.aclose()
    assert {"cancel": "session/cancel"} in logged(log)


async def test_a_free_usage_limit_keeps_its_status_and_wait(tmp_path: Path) -> None:
    client = opencode_client(tmp_path / "log.jsonl")
    try:
        session = await client.new_session(cwd=str(tmp_path), system_prompt="x", model=None)
        with pytest.raises(AcpError) as caught:
            await client.prompt(session, "FREE_LIMIT", timeout_s=20)
    finally:
        await client.aclose()
    assert caught.value.status == 429 and caught.value.retry_after_s == 4003.0


async def test_a_tool_call_between_prompts_is_cancelled_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review of D-23: the guard sat after `if collector is None: return`, so a tool call the agent started while no
    prompt was running was ignored without even a log line."""
    client = AcpClient(["opencode", "acp"], kind="opencode")
    cancelled: list[str] = []

    async def record(session_id: str) -> None:
        cancelled.append(session_id)

    monkeypatch.setattr(client, "_cancel_quietly", record)
    client._on_update({"sessionId": "s-idle", "update": {"sessionUpdate": "tool_call", "title": "read"}})  # pyright: ignore[reportPrivateUsage]
    await asyncio.sleep(0)
    assert cancelled == ["s-idle"]
