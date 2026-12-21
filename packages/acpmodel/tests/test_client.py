from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from codefactory.acpmodel.client import AcpClient, AcpError, ReplyLimits, agent_env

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
