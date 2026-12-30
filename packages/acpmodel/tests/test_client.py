from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from codefactory.acpmodel.client import (
    ANTIGRAVITY_MODE,
    CODEX_LOCKDOWN,
    CODEX_MODE,
    HARNESS_TOOLS_NOTE,
    OPENCODE_AGENT,
    AcpClient,
    AcpError,
    ReplyLimits,
    agent_env,
    agent_kind,
    prepare_codex_home,
    split_model,
    with_antigravity_flags,
)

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
    assert logged[0]["files"] == [], "it starts in an empty folder, not in the server's (its code, its .env)"
    assert Path(str(logged[0]["cwd"])) != Path.cwd()
    assert logged[1]["env"] == {
        "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
        "CLAUDE_CODE_DISABLE_ATTACHMENTS": "1",  # "@/a/path" in a prompt stays text
    }
    params = logged[2]["session_new"]
    assert isinstance(params, dict)
    assert params["systemPrompt"] == {"mode": "override", "content": [{"type": "text", "text": "Be a model."}]}
    assert params["mcpServers"] == []
    options = params["_meta"]["claudeCode"]["options"]  # pyright: ignore[reportUnknownVariableType]
    assert {k: options[k] for k in ("tools", "settingSources", "strictMcpConfig", "model")} == {
        "tools": [],
        "settingSources": [],
        "strictMcpConfig": True,
        "model": "opus",
    }
    assert "Read(//**)" in options["settings"]["permissions"]["deny"], "the second lock on this computer's files"


async def test_permission_requests_are_refused(tmp_path: Path) -> None:
    client = AcpClient([sys.executable, str(FAKE)], env={"PATH": "/usr/bin:/bin"})
    try:
        session = await client.new_session(cwd=str(tmp_path), system_prompt="x", model=None)
        outcome = await client.prompt(session, "ASK_PERMISSION", timeout_s=10)
    finally:
        await client.aclose()
    assert json.loads(outcome.text) == {"outcome": {"outcome": "cancelled"}}


async def test_lines_that_are_no_messages_do_not_end_the_conversation(tmp_path: Path) -> None:
    client = AcpClient([sys.executable, str(FAKE)])
    try:
        session = await client.new_session(cwd=str(tmp_path), system_prompt="x", model=None)
        outcome = await client.prompt(session, "ODD_LINES here", timeout_s=20)
        assert outcome.text
    finally:
        await client.aclose()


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
    assert env == {"HOME": "/h", "ENABLE_CLAUDEAI_MCP_SERVERS": "false", "CLAUDE_CODE_DISABLE_ATTACHMENTS": "1"}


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
    assert agent_kind(["/x/node_modules/.bin/codex-acp"]) == "codex"
    assert agent_kind(["npx", "-y", "@agentclientprotocol/codex-acp@2.18.0"]) == "codex"
    assert agent_kind(["/Users/me/.gemini/bin/agy", "acp"]) == "antigravity"
    assert agent_kind(["agy", "acp"]) == "antigravity"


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


async def test_a_tool_call_the_agent_starts_on_its_own_is_cancelled_and_reported(tmp_path: Path) -> None:
    """The bridge asks the model again (it must write the call as text), so the client reports the attempt."""
    log = tmp_path / "log.jsonl"
    client = opencode_client(log)
    try:
        session = await client.new_session(cwd=str(tmp_path), system_prompt="x", model=None)
        outcome = await client.prompt(session, "USE_TOOL please", timeout_s=20)
    finally:
        await client.aclose()
    assert outcome.tool_attempt == "read" and outcome.cut_short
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


# ---------------------------------------------------------------------------------------------- Codex, Antigravity

CONFIGURED = Path(__file__).with_name("fake_configured_agent.py")


def configured_client(log: Path, kind: str, home: Path | None = None, **env: str) -> AcpClient:
    base = {"PATH": "/usr/bin:/bin", "FAKE_ACP_LOG": str(log), "FAKE_KIND": kind, "CLAUDE_CODE_ENTRYPOINT": "x", **env}
    return AcpClient([sys.executable, str(CONFIGURED)], env=base, kind=kind, codex_home=home)  # type: ignore[arg-type]


def test_split_model_reads_an_effort_suffix() -> None:
    assert split_model("gpt-6-luna[high]") == ("gpt-6-luna", "high")
    assert split_model("gemini-helium") == ("gemini-helium", None)
    assert split_model("opencode/big-pickle") == ("opencode/big-pickle", None)


def test_codex_runs_in_its_own_home_locked_down_without_the_users_settings(tmp_path: Path) -> None:
    env = agent_env(
        {"PATH": "/bin", "CODEX_HOME": "/u/.codex", "CODEX_CONFIG": "{}", "CODEX_API_KEY": "k", "HOME": "/h"},
        "codex",
        codex_home=tmp_path,
    )
    assert env["CODEX_HOME"] == str(tmp_path) and env["CODEX_API_KEY"] == "k"
    assert json.loads(env["CODEX_CONFIG"]) == CODEX_LOCKDOWN
    assert env["INITIAL_AGENT_MODE"] == CODEX_MODE == "read-only" and env["NO_BROWSER"] == "1"
    off = {name for name, on in CODEX_LOCKDOWN["features"].items() if not on}
    assert {"shell_tool", "unified_exec", "view_image", "multi_agent", "apps", "plugins", "hooks"} <= off
    assert CODEX_LOCKDOWN["mcp_servers"] == {} and CODEX_LOCKDOWN["project_doc_max_bytes"] == 0
    assert "CODEX_CONFIG" not in agent_env({"PATH": "/bin"}, "claude")


def test_the_codex_home_links_only_the_users_sign_in(tmp_path: Path) -> None:
    user = tmp_path / "user-codex"
    user.mkdir()
    (user / "auth.json").write_text("{}")
    (user / "AGENTS.md").write_text("my own rules")
    home = prepare_codex_home(tmp_path / "bridge-home", {"CODEX_HOME": str(user)})
    assert (home / "auth.json").is_symlink() and (home / "auth.json").resolve() == (user / "auth.json").resolve()
    assert sorted(p.name for p in home.iterdir()) == ["auth.json"]
    prepare_codex_home(home, {"CODEX_HOME": str(user)})  # again: unchanged
    assert (home / "auth.json").resolve() == (user / "auth.json").resolve()
    real = tmp_path / "other-home"
    real.mkdir()
    (real / "auth.json").write_text('{"own": true}')  # a sign-in of the bridge's own is never replaced
    prepare_codex_home(real, {"CODEX_HOME": str(user)})
    assert not (real / "auth.json").is_symlink()


def test_antigravity_gets_its_own_app_data_and_no_default_customizations() -> None:
    command = with_antigravity_flags(["agy", "acp"])
    assert command[:2] == ["agy", "acp"]
    assert "--app-data-dir=cf-acpmodel" in command and "--include-default-customizations=false" in command
    assert with_antigravity_flags(["agy", "acp", "--app-data-dir", "mine"]).count("--app-data-dir=cf-acpmodel") == 0


@pytest.mark.parametrize("kind", ["codex", "antigravity"])
async def test_a_configured_session_appends_the_system_prompt_and_sets_mode_model_and_effort(
    tmp_path: Path, kind: str
) -> None:
    log = tmp_path / "log.jsonl"
    model = "gpt-5.6-luna[high]" if kind == "codex" else "gemini-4-hydrogen[low]"
    client = configured_client(log, kind, home=tmp_path / "home", CODEX_HOME=str(tmp_path / "none"))
    try:
        session = await client.new_session(cwd=str(tmp_path), system_prompt="SYSTEM RULES", model=model)
        first = await client.prompt(session, "[user]\nFix it.", timeout_s=20)
    finally:
        await client.aclose()
    assert first.text == "echo:[user]\nFix it."  # the system prompt went with the session, not the prompt
    assert first.input_tokens == 5 and first.cached_read_tokens == 20 and first.model == model
    entries = logged(log)
    new = next(e["session_new"] for e in entries if "session_new" in e)
    assert new["systemPrompt"]["mode"] == "append"
    assert new["systemPrompt"]["content"] == [{"type": "text", "text": f"{HARNESS_TOOLS_NOTE}\n\nSYSTEM RULES"}]
    assert new["mcpServers"] == []
    assert (new.get("_meta") == {"codex": {"ephemeral": True}}) is (kind == "codex")
    sets = {e["set"]["configId"]: e["set"]["value"] for e in entries if "set" in e}
    effort = "reasoning_effort" if kind == "codex" else "thought_level"
    name, level = split_model(model)
    assert sets == {
        **({"mode": CODEX_MODE} if kind == "codex" else {}),  # Antigravity's default mode already asks
        "model": name,
        effort: level,
    }
    assert ANTIGRAVITY_MODE == "default"
    env = entries[0]["env"]
    assert "CLAUDE_CODE_ENTRYPOINT" not in env
    if kind == "codex":
        assert env["CODEX_HOME"] == str(tmp_path / "home") and env["INITIAL_AGENT_MODE"] == "read-only"
    else:
        assert "--app-data-dir=cf-acpmodel" in entries[0]["argv"]


async def test_a_model_codex_does_not_offer_is_a_clear_error(tmp_path: Path) -> None:
    client = configured_client(tmp_path / "log.jsonl", "codex", home=tmp_path / "home")
    try:
        with pytest.raises(AcpError, match=r"Codex has no model .opus.*gpt-6-luna"):
            await client.new_session(cwd=str(tmp_path), system_prompt="x", model="opus")
        with pytest.raises(AcpError, match=r"Codex has no reasoning effort .ultra."):
            await client.new_session(cwd=str(tmp_path), system_prompt="x", model="gpt-6-luna[ultra]")
    finally:
        await client.aclose()


async def test_codex_starting_apply_patch_is_cancelled_and_reported(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    client = configured_client(log, "codex", home=tmp_path / "home")
    try:
        session = await client.new_session(cwd=str(tmp_path), system_prompt="x", model=None)
        outcome = await client.prompt(session, "USE_TOOL", timeout_s=20)
    finally:
        await client.aclose()
    assert outcome.tool_attempt == "apply_patch" and outcome.text == "Editing."
    assert {"cancel": "session/cancel"} in logged(log)


async def test_a_reply_that_streams_nothing_is_given_up(tmp_path: Path) -> None:
    """Phase 5: three replies hung about 3 minutes each before failing. A silent reply is now given up and cancelled."""
    from codefactory.acpmodel.client import StalledError

    log = tmp_path / "log.jsonl"
    client = AcpClient([sys.executable, str(FAKE)], env={"PATH": "/usr/bin:/bin", "FAKE_ACP_LOG": str(log)})
    client.idle_timeout_s = 0.4
    try:
        session = await client.new_session(cwd=str(tmp_path), system_prompt="x", model=None)
        with pytest.raises(StalledError):
            await client.prompt(session, "HANG", timeout_s=30)
        assert (await client.prompt(session, "a b", timeout_s=10)).text == "b a", "the client still works"
    finally:
        await client.aclose()
    assert any("cancel" in json.loads(line) for line in log.read_text().splitlines())


async def test_a_model_that_thinks_for_long_is_not_taken_for_a_hung_one(tmp_path: Path) -> None:
    """N6: planning a whole project took more than two minutes of thinking, of which the adapter passes nothing on. All
    six tries were given up, and the task failed. The model's own stream is asked for, and counts as a sign of life."""
    log = tmp_path / "log.jsonl"
    client = AcpClient([sys.executable, str(FAKE)], env={"PATH": "/usr/bin:/bin", "FAKE_ACP_LOG": str(log)})
    client.idle_timeout_s = 0.5
    try:
        session = await client.new_session(cwd=str(tmp_path), system_prompt="x", model=None)
        outcome = await client.prompt(session, "THINK well", timeout_s=30)
    finally:
        await client.aclose()
    assert outcome.text == "well THINK", "what the stream says is not part of the reply"
    entries = [json.loads(line) for line in log.read_text().splitlines()]
    asked = next(entry["session_new"] for entry in entries if "session_new" in entry)
    wanted = asked["_meta"]["claudeCode"]["emitRawSDKMessages"]
    assert {"type": "stream_event"} in wanted and {"type": "system", "subtype": "thinking_tokens"} in wanted


def test_agents_that_say_nothing_while_the_model_thinks_get_longer() -> None:
    assert AcpClient(["codex-acp"]).idle_timeout_s > AcpClient(["claude-agent-acp"]).idle_timeout_s


async def test_a_reply_nobody_waits_for_is_cancelled(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    client = AcpClient([sys.executable, str(FAKE)], env={"PATH": "/usr/bin:/bin", "FAKE_ACP_LOG": str(log)})
    try:
        session = await client.new_session(cwd=str(tmp_path), system_prompt="x", model=None)
        asking = asyncio.create_task(client.prompt(session, "HANG", timeout_s=30))
        await asyncio.sleep(0.2)
        asking.cancel()
        await asyncio.wait({asking})
        assert (await client.prompt(session, "a b", timeout_s=10)).text == "b a", "the client still works"
    finally:
        await client.aclose()
    assert any("cancel" in json.loads(line) for line in log.read_text().splitlines())
