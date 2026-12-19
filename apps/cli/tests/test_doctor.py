from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from codefactory.cli.doctor import (
    CheckLine,
    DoctorContext,
    Status,
    is_placeholder_model,
    print_doctor,
    run_doctor,
)
from codefactory.cli.testing import Captured, FakeDiagnostics, FakeProfiles, FakeServices, FakeToolCall, FakeToolChecker
from codefactory.contracts import AgentProfile, Limits, ModelRef
from codefactory.core import Settings, host_side_url

GOOD_LABELS = {"codefactory.agent_server_version": "1.73.1"}


def priced(model: str = "code-model", **limits: object) -> AgentProfile:
    return AgentProfile(
        name="default",
        model=ModelRef(model=model, input_cost_per_mtok=0.5, output_cost_per_mtok=1.5),
        limits=Limits.model_validate(limits),
    )


def vizhi(
    models_status: int = 200,
    chat_status: int = 200,
    chat_body: object = None,
    chat_headers: dict[str, str] | None = None,
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer cf-key"
        if request.url.path == "/v1/models":
            return httpx.Response(models_status, json={"data": []})
        if request.url.path == "/v1/chat/completions":
            body = chat_body if chat_body is not None else {"choices": [{"message": {"content": "OK"}}]}
            return httpx.Response(chat_status, json=body, headers=chat_headers)
        return httpx.Response(404)

    return httpx.MockTransport(handler)


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CF_VIZHI_BASE_URL", "https://vizhi.test")
    monkeypatch.setenv("CF_VIZHI_API_KEY", "cf-key")


async def doctor(
    services: FakeServices, transport: httpx.MockTransport | None = None, *, model_proxy: bool = False
) -> dict[str, CheckLine]:
    ctx = DoctorContext(
        Settings(_env_file=None, model_proxy=model_proxy),  # type: ignore[call-arg]
        services,
        "default",
        http_transport=transport or vizhi(),
        sdk_version=lambda: "1.73.1",
    )
    return {line.name: line for line in await run_doctor(ctx)}


def statuses(lines: dict[str, CheckLine]) -> dict[str, str]:
    return {name: line.status.value for name, line in lines.items()}


async def test_everything_passes(env: None) -> None:
    services = FakeServices(profiles_=FakeProfiles([priced()]), diagnostics_=FakeDiagnostics(labels=GOOD_LABELS))
    lines = await doctor(services, model_proxy=True)
    assert set(statuses(lines).values()) == {"pass"}, statuses(lines)
    assert list(lines) == [
        "Docker reachable",
        "Sandbox image present",
        "Image matches SDK version",
        "Profile 'default'",
        "Budget can be enforced",
        "Model endpoint reachable with the key",
        "Model answers",
        "Native tool call round-trips",
        "Model key stays out of sandboxes",
    ]
    assert services.tool_checker_ is not None and services.tool_checker_.calls == ["code-model"]


async def test_docker_down_skips_image_checks(env: None) -> None:
    services = FakeServices(profiles_=FakeProfiles([priced()]), diagnostics_=FakeDiagnostics(docker=None))
    s = statuses(await doctor(services))
    assert (s["Docker reachable"], s["Sandbox image present"], s["Image matches SDK version"]) == (
        "FAIL",
        "skip",
        "skip",
    )
    assert s["Model answers"] == "pass"  # independent checks still run


async def test_docker_driver_not_merged_yet(env: None) -> None:
    lines = await doctor(FakeServices(profiles_=FakeProfiles([priced()]), diagnostics_=None))
    assert lines["Docker reachable"].status is Status.failed
    assert "WS-2" in lines["Docker reachable"].hint


async def test_missing_image(env: None) -> None:
    services = FakeServices(profiles_=FakeProfiles([priced()]), diagnostics_=FakeDiagnostics(labels=None))
    lines = await doctor(services)
    assert lines["Sandbox image present"].status is Status.failed
    assert "build.sh" in lines["Sandbox image present"].hint
    assert lines["Image matches SDK version"].status is Status.skipped


@pytest.mark.parametrize(
    ("labels", "detail"),
    [({"codefactory.agent_server_version": "1.70.0"}, "image 1.70.0, SDK 1.73.1"), ({}, "no codefactory.")],
)
async def test_image_version_problems(env: None, labels: dict[str, str], detail: str) -> None:
    services = FakeServices(profiles_=FakeProfiles([priced()]), diagnostics_=FakeDiagnostics(labels=labels))
    line = (await doctor(services))["Image matches SDK version"]
    assert line.status is Status.failed
    assert detail in line.detail


@pytest.mark.parametrize(
    "model", ["CHANGE_ME", "<set MODEL_CODE>", "placeholder-model", "TODO", "SET-ME-coding-model-on-vizhi"]
)
async def test_placeholder_model_fails_and_skips_model_checks(env: None, model: str) -> None:
    services = FakeServices(profiles_=FakeProfiles([priced(model)]), diagnostics_=FakeDiagnostics(labels=GOOD_LABELS))
    lines = await doctor(services)
    assert lines["Profile 'default'"].status is Status.failed
    assert "MODEL_CODE" in lines["Profile 'default'"].hint
    assert lines["Model answers"].status is Status.skipped


def test_real_model_names_are_not_placeholders() -> None:
    for name in [
        "huggingface/meta-llama/Llama-3.3-70B-Instruct",
        "qwen3-coder-480b",
        "deepseek-r1",
        "offset-model-7b",
        "asset-me-v2",
    ]:
        assert not is_placeholder_model(name)


async def test_budget_without_prices_warns(env: None) -> None:
    profile = AgentProfile(name="default", model=ModelRef(model="code-model"))  # default budget 2.0, no prices
    services = FakeServices(profiles_=FakeProfiles([profile]), diagnostics_=FakeDiagnostics(labels=GOOD_LABELS))
    lines = await doctor(services)
    line = lines["Budget can be enforced"]
    assert line.status is Status.warning
    assert "input_cost_per_mtok" in line.hint
    assert lines["Native tool call round-trips"].status is Status.passed  # a warning does not stop the rest


async def test_no_budget_means_no_budget_line(env: None) -> None:
    profile = AgentProfile(name="default", model=ModelRef(model="m"), limits=Limits(max_budget_usd=None))
    lines = await doctor(FakeServices(profiles_=FakeProfiles([profile])))
    assert "Budget can be enforced" not in lines


async def test_unknown_profile(env: None) -> None:
    lines = await doctor(FakeServices(profiles_=FakeProfiles([priced().model_copy(update={"name": "other"})])))
    assert lines["Profile 'default'"].status is Status.failed
    assert lines["Model endpoint reachable with the key"].status is Status.skipped


async def test_missing_vizhi_settings() -> None:
    lines = await doctor(FakeServices(profiles_=FakeProfiles([priced()])))
    line = lines["Model endpoint reachable with the key"]
    assert line.status is Status.failed
    assert "CF_VIZHI_BASE_URL and CF_VIZHI_API_KEY not set" in line.detail
    assert lines["Model answers"].status is Status.skipped


async def test_vizhi_settings_from_env_file(isolated: Path) -> None:
    (isolated / ".env").write_text("CF_VIZHI_BASE_URL=https://vizhi.test\nCF_VIZHI_API_KEY=cf-key\n")
    lines = await doctor(FakeServices(profiles_=FakeProfiles([priced()])))
    assert lines["Model endpoint reachable with the key"].status is Status.passed


async def test_rejected_key(env: None) -> None:
    lines = await doctor(FakeServices(profiles_=FakeProfiles([priced()])), vizhi(models_status=401))
    assert "key rejected" in lines["Model endpoint reachable with the key"].detail
    assert lines["Model answers"].status is Status.skipped


async def test_model_error_is_shown_redacted(env: None) -> None:
    body = {"error": "unknown model; your header was Bearer abcdefghijklmnopqrstuvwxyz"}
    lines = await doctor(FakeServices(profiles_=FakeProfiles([priced()])), vizhi(chat_status=404, chat_body=body))
    line = lines["Model answers"]
    assert line.status is Status.failed
    assert "abcdefghijklmnop" not in line.detail
    assert lines["Native tool call round-trips"].status is Status.skipped


@pytest.mark.parametrize(("headers", "wait"), [({"Retry-After": "4004"}, "about 67 min"), (None, "")])
async def test_a_usage_limit_says_wait_not_check_the_model_name(
    env: None, headers: dict[str, str] | None, wait: str
) -> None:
    """Overnight 2026-12-23: OpenCode's free limit (HTTP 429) got the hint "Check the model name in the profile", which
    sends the user the wrong way; the model name was fine."""
    body = {"error": {"message": "The model's usage limit is reached", "code": "rate_limited"}}
    transport = vizhi(chat_status=429, chat_body=body, chat_headers=headers)
    line = (await doctor(FakeServices(profiles_=FakeProfiles([priced()])), transport))["Model answers"]
    assert line.status is Status.failed
    assert "model name" not in line.hint
    assert "usage limit" in line.hint and wait in line.hint


async def test_tool_call_failure(env: None) -> None:
    checker = FakeToolChecker(FakeToolCall(ok=False, detail="no tool_calls in the reply"))
    lines = await doctor(FakeServices(profiles_=FakeProfiles([priced()]), tool_checker_=checker))
    line = lines["Native tool call round-trips"]
    assert (line.status, line.detail) == (Status.failed, "no tool_calls in the reply")


async def test_tool_check_not_merged_yet(env: None) -> None:
    lines = await doctor(FakeServices(profiles_=FakeProfiles([priced()]), tool_checker_=None))
    assert "WS-3" in lines["Native tool call round-trips"].hint


def test_print_doctor_exit_codes() -> None:
    ok = [CheckLine("a", Status.passed, "fine"), CheckLine("b", Status.warning, "hmm", "do x")]
    captured = Captured()
    assert print_doctor(ok, captured.output) == 0
    assert "fix: do x" in captured.out
    assert "0 failed, 1 warning(s)." in captured.out
    assert print_doctor([CheckLine("c", Status.failed, "bad", "fix it")], Captured().output) == 1


async def test_key_never_printed(env: None) -> None:
    services = FakeServices(profiles_=FakeProfiles([priced()]), diagnostics_=FakeDiagnostics(labels=GOOD_LABELS))
    captured = Captured()
    print_doctor(list((await doctor(services)).values()), captured.output)
    assert "cf-key" not in captured.out + captured.err


async def test_an_endpoint_that_reports_cost_makes_the_budget_enforceable(env: None) -> None:
    # Harness eval F5/F6: the ACP bridge reports usage.cost; the SDK uses it when the profile has no prices.
    profile = AgentProfile(name="default", model=ModelRef(model="code-model"))  # budget 2.0, no prices
    body = {
        "choices": [{"message": {"content": "OK"}}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 1, "cost": 0.0021},
    }
    services = FakeServices(profiles_=FakeProfiles([profile]), diagnostics_=FakeDiagnostics(labels=GOOD_LABELS))
    lines = await doctor(services, vizhi(chat_body=body))
    assert lines["Budget can be enforced"].status is Status.passed
    assert "cost the endpoint reports" in lines["Budget can be enforced"].detail


def test_a_sandbox_facing_url_is_checked_on_loopback() -> None:
    # Harness eval F6: CF_ACP_BRIDGE_URL=http://host.docker.internal:8791 failed "reachable" on the host.
    assert host_side_url("http://host.docker.internal:8791") == "http://127.0.0.1:8791"
    assert host_side_url("http://host.docker.internal:8791/v1") == "http://127.0.0.1:8791/v1"
    assert host_side_url("https://api.vizhiops.gtools.in") == "https://api.vizhiops.gtools.in"


async def test_missing_settings_name_the_profiles_own_variables(env: None) -> None:
    profile = AgentProfile(name="default", model=ModelRef(model="m", base_url_env="CF_X_URL", api_key_env="CF_X_KEY"))
    lines = await doctor(FakeServices(profiles_=FakeProfiles([profile])))
    line = lines["Model endpoint reachable with the key"]
    assert "CF_X_URL and CF_X_KEY not set" in line.detail


async def test_the_doctor_warns_when_the_model_key_would_enter_sandboxes(env: None) -> None:
    lines = await doctor(FakeServices(profiles_=FakeProfiles([priced()])))
    line = lines["Model key stays out of sandboxes"]
    assert line.status is Status.warning and "CF_MODEL_PROXY" in line.hint
