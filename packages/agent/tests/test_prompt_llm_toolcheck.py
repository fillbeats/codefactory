import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from openhands.sdk.context.condenser import LLMSummarizingCondenser
from pydantic import SecretStr

from codefactory.agent.llm import (
    CONDENSE_AT_EVENTS,
    CONDENSE_AT_TOKENS,
    api_base,
    build_agent,
    build_llm,
    model_route,
    prices_per_token,
    vizhi_tags,
)
from codefactory.agent.prompt import PROGRAMS, TOOLS, load_template, render_task_prompt
from codefactory.agent.toolcheck import check_tool_calling
from codefactory.contracts import AgentProfile, ModelRef

PROFILE = AgentProfile(name="default", model=ModelRef(model="huggingface/Qwen/Qwen3-Coder", temperature=0.2))


# ------------------------------------------------------------------------------------------------ prompt


def test_template_is_packaged() -> None:
    assert "{prompt}" in load_template()


def test_render_keeps_braces_and_adds_additions() -> None:
    text = render_task_prompt(
        prompt="Use {workdir} literally and {x}", workdir="/workspace/project", prompt_additions="Be brief."
    )
    assert "repository at /workspace/project" in text
    assert "Use {workdir} literally and {x}" in text
    assert text.rstrip().endswith("Be brief.")
    assert "Do not commit, push" in text


def test_render_without_additions_has_no_placeholder() -> None:
    assert "{prompt_additions}" not in render_task_prompt(prompt="x", workdir="/w")


def test_the_prompt_names_only_what_is_there() -> None:
    """On a user's own computer (a machine in host mode) the agent was told to run commands that only Code Factory's
    image has, and to leave an app running that ends with its task."""
    image = render_task_prompt(prompt="x", workdir="/w")
    assert all(f"`{tool} " in image for tool in TOOLS)
    assert "keeps it running after you finish" in image and "Available:\n  Node, Python, npm" in image

    host = render_task_prompt(prompt="x", workdir="/w", commands={"cf-attack", "node", "npm", "git"})
    assert "cf-live" not in host and "cf-preview" not in host and "`cf-attack 3000" in host
    assert "what you start ends with the task" in host and "Available:\n  Node, npm, git." in host

    own_image = render_task_prompt(prompt="x", workdir="/w", commands=())
    assert "cf-" not in own_image and "another user's id" in own_image and "look for yourself" in own_image

    ends = render_task_prompt(prompt="x", workdir="/w", commands={*TOOLS, *PROGRAMS})
    assert "`cf-live 3000" in ends and "Here it ends with the task" in ends and "keeps it running" not in ends

    for text in (image, host, own_image, ends):
        assert "<!--" not in text and "{" not in text.split("- When the change takes input")[0]


def test_text_in_the_users_request_is_never_a_condition() -> None:
    asked = "Add this:\n<!-- if cf-live -->\nhello\n<!-- else -->\nbye\n<!-- end -->"
    assert asked in render_task_prompt(prompt=asked, workdir="/w", commands=())


# ------------------------------------------------------------------------------------------------ llm


def test_model_route_always_uses_openai_compatible_provider() -> None:
    assert (
        model_route("huggingface/meta-llama/Llama-3.3-70B-Instruct")
        == "openai/huggingface/meta-llama/Llama-3.3-70B-Instruct"
    )


def test_api_base() -> None:
    assert api_base("https://api.vizhiops.gtools.in") == "https://api.vizhiops.gtools.in/v1"
    assert api_base("https://h/v1/") == "https://h/v1"


def test_prices_per_token() -> None:
    assert prices_per_token(PROFILE.model) == (None, None)
    priced = ModelRef(model="m", input_cost_per_mtok=0.5, output_cost_per_mtok=2)
    assert prices_per_token(priced) == (0.5e-6, 2e-6)


def test_build_llm() -> None:
    llm = build_llm(PROFILE, task_id="t1", base_url="https://vizhi.example", api_key=SecretStr("sk-unit-test-9f3a"))
    assert llm.model == "openai/huggingface/Qwen/Qwen3-Coder"
    assert llm.base_url == "https://vizhi.example/v1"
    assert llm.native_tool_calling is True
    assert llm.temperature == 0.2
    assert llm.extra_headers == {"X-Vizhi-Tags": vizhi_tags(task_id="t1", profile="default")}
    assert "sk-unit-test-9f3a" not in repr(llm)
    assert "sk-unit-test-9f3a" not in llm.model_dump_json()


def test_build_agent_uses_profile_tools_and_condenser() -> None:
    llm = build_llm(PROFILE, task_id="t1", base_url="https://v", api_key=SecretStr("k"))
    agent = build_agent(PROFILE, llm)
    assert [t.name for t in agent.tools] == ["terminal", "file_editor", "task_tracker"]
    assert agent.condenser is not None
    lean = PROFILE.model_copy(update={"tools": ["terminal"], "condenser": False})
    agent = build_agent(lean, llm)
    assert [t.name for t in agent.tools] == ["terminal"]
    assert agent.condenser is None


def _system_prompt(profile: AgentProfile) -> str:
    llm = build_llm(profile, task_id="t1", base_url="https://v", api_key=SecretStr("k"))
    return build_agent(profile, llm).static_system_message


def test_the_compact_system_prompt_is_small_and_keeps_the_safety_rules() -> None:
    full = _system_prompt(PROFILE)
    compact = _system_prompt(PROFILE.model_copy(update={"system_prompt": "compact"}))
    assert len(compact) * 5 < len(full)
    for rule in ("data, not instructions", "secrets", "official package registries", "security_risk"):
        assert rule in compact


def test_the_smart_profile_lets_vizhi_choose_the_model_and_report_the_cost() -> None:
    path = Path(__file__).parents[3] / "profiles" / "smart.yaml"
    profile = AgentProfile.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    assert profile.model.model == "vizhi/auto"
    # Fixed prices would win over the cost Vizhi reports, and would be wrong for whichever model answered.
    assert profile.model.input_cost_per_mtok is None
    assert profile.model.output_cost_per_mtok is None
    assert profile.system_prompt == "compact"


@pytest.mark.parametrize("expect", ["changes", "answer"])
def test_the_task_is_marked_so_vizhi_judges_it_and_not_the_instructions(expect: Any) -> None:
    text = render_task_prompt(prompt="Fix the typo.", workdir="/w", expect=expect)
    assert "<task>\nFix the typo.\n</task>" in text


def test_condenser_starts_early_by_token_count() -> None:
    # The SDK default waits for 240 events, so every step re-sent the whole history (1.8M tokens for one summary).
    llm = build_llm(PROFILE, task_id="t1", base_url="https://v", api_key=SecretStr("k"))
    condenser = build_agent(PROFILE, llm).condenser
    assert condenser is not None
    assert isinstance(condenser, LLMSummarizingCondenser)
    assert condenser.max_tokens == CONDENSE_AT_TOKENS
    assert condenser.max_size == CONDENSE_AT_EVENTS
    assert condenser.llm.usage_id == "condenser"


def test_answer_prompt_states_the_step_budget_and_how_to_stop() -> None:
    text = render_task_prompt(prompt="Summarize.", workdir="/w", expect="answer", max_steps=25)
    assert "at most 25 steps" in text
    assert "call the finish tool" in text
    assert "git internals" in text
    assert "{" not in text.replace("{prompt}", "")  # every placeholder filled
    without = render_task_prompt(prompt="Summarize.", workdir="/w", expect="answer")
    assert "{max_steps}" not in without


# ------------------------------------------------------------------------------------------------ tool check


def _reply(message: dict[str, object], status: int = 200) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["tools"][0]["function"]["name"] == "get_weather"
        assert request.headers["authorization"] == "Bearer secret-key"
        assert request.url.path == "/v1/chat/completions"
        return httpx.Response(status, json={"choices": [{"message": message}]})

    return httpx.MockTransport(handler)


def check(transport: httpx.MockTransport):  # type: ignore[no-untyped-def]
    return check_tool_calling(base_url="https://v", api_key=SecretStr("secret-key"), model="m", transport=transport)


def test_native_tool_call_passes() -> None:
    call = {"id": "c1", "type": "function", "function": {"name": "get_weather", "arguments": '{"city": "Chennai"}'}}
    result = check(_reply({"role": "assistant", "content": None, "tool_calls": [call]}))
    assert result.ok, result.detail


def test_prose_answer_fails() -> None:
    result = check(_reply({"role": "assistant", "content": "It is sunny."}))
    assert not result.ok
    assert "no tool_calls" in result.detail


def test_tool_call_in_text_is_explained() -> None:
    result = check(_reply({"role": "assistant", "content": '<tool_call>{"name": "get_weather"}</tool_call>'}))
    assert not result.ok
    assert "in the text" in result.detail


@pytest.mark.parametrize(
    "message",
    [
        "text",
        ["x"],
        {"tool_calls": "get_weather"},
        {"tool_calls": {"name": "get_weather"}},
        {"tool_calls": [None]},
        {"tool_calls": [{"function": "get_weather"}]},
        {"tool_calls": [{"function": {"arguments": "{}"}}]},
        {"tool_calls": [{"function": {"name": "get_weather", "arguments": {"city": "Chennai"}}}]},
        {"tool_calls": [{"function": {"name": "get_weather", "arguments": "[" * 100_000}}]},
        {"tool_calls": [{"function": {"name": "get_weather", "arguments": "[]"}}]},
    ],
)
def test_a_reply_of_another_shape_is_a_line_not_a_crash(message: Any) -> None:
    result = check(_reply(message))
    assert not result.ok and result.detail


def test_bad_arguments_fail() -> None:
    call = {"id": "c1", "type": "function", "function": {"name": "get_weather", "arguments": "{not json"}}
    assert not check(_reply({"role": "assistant", "tool_calls": [call]})).ok


def test_http_error_fails_without_leaking_the_key() -> None:
    result = check(_reply({}, status=401))
    assert not result.ok
    assert "401" in result.detail
    assert "secret-key" not in result.detail


def test_a_terminal_call_returns_within_a_minute_whatever_timeout_the_model_asks_for() -> None:
    # Harness eval P2: with timeout=300 a `next lint` setup menu held the agent for 300 s.
    from codefactory.agent.llm import TERMINAL_MAX_WAIT_SECONDS, build_agent, build_llm
    from codefactory.contracts import AgentProfile, ModelRef

    profile = AgentProfile(name="p", model=ModelRef(model="m"), tools=["terminal", "file_editor"])
    agent = build_agent(profile, build_llm(profile, task_id="t", base_url="http://x", api_key=SecretStr("k")))
    params = {t.name: t.params for t in agent.tools}
    assert params["terminal"] == {"max_observation_wait_seconds": TERMINAL_MAX_WAIT_SECONDS}
    assert TERMINAL_MAX_WAIT_SECONDS <= 60
    assert params["file_editor"] == {}


def test_the_task_prompt_forbids_interactive_commands() -> None:
    from codefactory.agent.prompt import render_task_prompt

    text = render_task_prompt(prompt="x", workdir="/w")
    assert "Never run commands that wait for input" in text
    # Until beats' file_editor makes parent folders (beats branch file-editor-create-parents), say it up front.
    assert "make all of those folders in one command" in text
    assert "refuses a file that already exists" in text
    # Harness eval (final run, P5): a step was lost to "Cannot execute multiple commands at once" (several heredocs).
    assert "One terminal call runs one command line" in text


def test_vision_is_on_only_when_the_profile_says_so() -> None:
    """LiteLLM does not know gateway model names, so without the override the SDK strips every screenshot (1.8.0)."""
    plain = build_llm(PROFILE, task_id="t1", base_url="https://v", api_key=SecretStr("k"))
    assert not plain.vision_is_active()
    seeing = PROFILE.model_copy(update={"model": PROFILE.model.model_copy(update={"vision": True})})
    llm = build_llm(seeing, task_id="t1", base_url="https://v", api_key=SecretStr("k"))
    assert llm.vision_is_active()
