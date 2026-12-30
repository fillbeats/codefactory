import ast
import inspect
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import BaseModel, SecretStr, TypeAdapter, ValidationError

import codefactory.contracts as contracts
from codefactory.contracts import (
    SUMMARY_MAX_CHARS,
    AgentProfile,
    CheckResult,
    DiffStats,
    ErrorInfo,
    LimitOverrides,
    Limits,
    LocalRepoSource,
    ModelRef,
    NetworkPolicy,
    RunMetrics,
    RunResult,
    SandboxHandle,
    SandboxSpec,
    TaskEvent,
    TaskEventKind,
    TaskSpec,
    TaskStatus,
)

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
TASK_ID = "01936f3e-8b2a-7c4d-9e5f-0a1b2c3d4e5f"


def _metrics() -> RunMetrics:
    return RunMetrics(
        duration_s=12.5,
        agent_duration_s=10.0,
        iterations=7,
        prompt_tokens=1000,
        completion_tokens=200,
        cost_usd=0.01,
        model="code-model",
    )


def _result(**changes: object) -> RunResult:
    values: dict[str, object] = {
        "task_id": TASK_ID,
        "status": TaskStatus.succeeded,
        "agent_finished": True,
        "summary": "Added GET /health",
        "diff_stats": DiffStats(files_changed=2, insertions=20, deletions=1, files=["src/server.js", "test/h.js"]),
        "checks": [CheckResult(command="npm test", exit_code=0, duration_s=1.2, output_tail="ok")],
        "metrics": _metrics(),
        "error": None,
        "artifacts_path": ".cf/runs/x",
    }
    values.update(changes)
    return RunResult.model_validate(values)


EXAMPLES: list[BaseModel] = [
    Limits(),
    LimitOverrides(max_wall_seconds=60),
    LocalRepoSource(path="/repo"),
    TaskSpec(id=TASK_ID, prompt="Add /health", repo=LocalRepoSource(path="/repo"), checks=["npm test"]),
    ModelRef(model="code-model", temperature=0.2),
    ModelRef(model="code-model", input_cost_per_mtok=3.0, output_cost_per_mtok=15.0),
    TaskSpec(id=TASK_ID, prompt="p", repo=LocalRepoSource(path="/r"), hidden_checks_dir="/evals/hidden/x"),
    AgentProfile(name="default", model=ModelRef(model="code-model")),
    NetworkPolicy(),
    SandboxSpec(image="codefactory-sandbox:local", env={"A": "b"}, labels={"x": "y"}),
    TaskEvent(task_id=TASK_ID, seq=1, at=NOW, kind=TaskEventKind.command, summary="npm test", data={"n": 1}),
    ErrorInfo(code="checks_failed", message="1 check failed"),
    _metrics(),
    _result(),
]


# --- valid examples and JSON round trip ---------------------------------------------------------------------


@pytest.mark.parametrize("model", EXAMPLES, ids=lambda m: type(m).__name__)
def test_json_round_trip(model: BaseModel) -> None:
    again = type(model).model_validate_json(model.model_dump_json())
    assert again == model


def test_sandbox_handle_round_trip_keeps_secret_out_of_json() -> None:
    handle = SandboxHandle(
        id="c1",
        provider="docker",
        url="http://127.0.0.1:49152",
        session_key=SecretStr("very-secret-session-key"),
        created_at=NOW,
        expires_at=NOW + timedelta(hours=1),
    )
    dumped = handle.model_dump_json()
    assert "very-secret-session-key" not in dumped
    assert "very-secret-session-key" not in repr(handle)
    assert handle.session_key.get_secret_value() == "very-secret-session-key"


# --- inputs forbid extras, outputs ignore them ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "valid"),
    [
        (Limits, {}),
        (LimitOverrides, {}),
        (LocalRepoSource, {"path": "/r"}),
        (TaskSpec, {"id": TASK_ID, "prompt": "p", "repo": {"kind": "local", "path": "/r"}}),
        (ModelRef, {"model": "m"}),
        (AgentProfile, {"name": "n", "model": {"model": "m"}}),
        (NetworkPolicy, {}),
        (SandboxSpec, {"image": "i"}),
    ],
)
def test_inputs_forbid_unknown_fields(model: type[BaseModel], valid: dict[str, object]) -> None:
    model.model_validate(valid)
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        model.model_validate({**valid, "typo_field": 1})


def test_outputs_ignore_unknown_fields_from_newer_writers() -> None:
    raw = json.loads(_result().model_dump_json())
    raw["field_added_later"] = "x"
    assert RunResult.model_validate(raw) == _result()


def test_models_are_frozen() -> None:
    with pytest.raises(ValidationError):
        Limits().max_iterations = 5  # type: ignore[misc]


# --- invalid examples -----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "data"),
    [
        (Limits, {"max_iterations": 0}),
        (Limits, {"max_budget_usd": -1}),
        (ModelRef, {"model": "m", "input_cost_per_mtok": -0.5}),
        (ModelRef, {"model": "m", "output_cost_per_mtok": -1}),
        (TaskSpec, {"id": TASK_ID, "prompt": "", "repo": {"kind": "local", "path": "/r"}}),
        (AgentProfile, {"name": "n", "model": {"model": "m"}, "tools": ["browser"]}),
        (SandboxSpec, {"image": "i", "network": {"mode": "closed"}}),
        (TaskEvent, {"task_id": "t", "seq": 0, "at": NOW.isoformat(), "kind": "status", "summary": "s"}),
        (TaskEvent, {"task_id": "t", "seq": 1, "at": "2026-12-20T12:00:00", "kind": "status", "summary": "s"}),
        (TaskEvent, {"task_id": "t", "seq": 1, "at": NOW.isoformat(), "kind": "nope", "summary": "s"}),
    ],
)
def test_invalid_examples_are_rejected(model: type[BaseModel], data: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        model.model_validate(data)


def test_repo_source_needs_kind_in_json_but_not_from_code() -> None:
    spec = TaskSpec(id=TASK_ID, prompt="p", repo=LocalRepoSource(path="/r"))
    assert spec.repo.kind == "local"
    TaskSpec.model_validate({"id": TASK_ID, "prompt": "p", "repo": {"kind": "local", "path": "/r"}})
    with pytest.raises(ValidationError):
        TaskSpec.model_validate({"id": TASK_ID, "prompt": "p", "repo": {"path": "/r"}})


def test_repo_excludes_default_is_not_shared() -> None:
    first, second = LocalRepoSource(path="/a"), LocalRepoSource(path="/b")
    assert first.exclude == list(contracts.DEFAULT_REPO_EXCLUDES)
    assert first.exclude is not second.exclude


# --- limit merging --------------------------------------------------------------------------------------------


def test_overrides_replace_only_the_fields_they_set() -> None:
    profile = Limits(max_iterations=100, max_budget_usd=5.0, max_wall_seconds=900)
    merged = profile.with_overrides(LimitOverrides(max_wall_seconds=60))
    assert merged == Limits(max_iterations=100, max_budget_usd=5.0, max_wall_seconds=60)


def test_empty_overrides_keep_profile_limits_including_no_budget_ceiling() -> None:
    profile = Limits(max_budget_usd=None)
    assert profile.with_overrides(LimitOverrides()) == profile


def test_overrides_survive_a_json_round_trip() -> None:
    spec = TaskSpec(id=TASK_ID, prompt="p", repo=LocalRepoSource(path="/r"), limits=LimitOverrides(max_iterations=5))
    stored = TaskSpec.model_validate_json(spec.model_dump_json())
    profile = Limits(max_iterations=100, max_budget_usd=5.0, max_wall_seconds=900)
    assert profile.with_overrides(stored.limits) == Limits(max_iterations=5, max_budget_usd=5.0, max_wall_seconds=900)


# --- events and results ---------------------------------------------------------------------------------------


def test_event_summary_is_one_line_and_capped() -> None:
    event = TaskEvent(task_id="t", seq=1, at=NOW, kind=TaskEventKind.agent_message, summary="a\nb  " + "x" * 400)
    assert "\n" not in event.summary
    assert len(event.summary) == SUMMARY_MAX_CHARS
    assert event.summary.startswith("a b ")
    assert event.summary.endswith("…")


def test_unknown_event_kinds_are_not_silently_accepted_by_the_enum() -> None:
    assert TaskEventKind("other") is TaskEventKind.other
    with pytest.raises(ValueError, match="not a valid"):
        TaskEventKind("renamed_upstream")


def test_terminal_statuses() -> None:
    terminal = {s for s in TaskStatus if s.is_terminal}
    assert terminal == {"succeeded", "failed", "cancelled", "timed_out", "budget_exceeded"}


def test_run_result_requires_terminal_status() -> None:
    with pytest.raises(ValidationError, match="terminal"):
        _result(status=TaskStatus.running_agent)


def test_succeeded_result_cannot_carry_error() -> None:
    with pytest.raises(ValidationError, match="succeeded"):
        _result(error=ErrorInfo(code="x", message="y"))
    failed = _result(status=TaskStatus.failed, error=ErrorInfo(code="checks_failed", message="1 failed"))
    assert failed.error is not None


def test_check_result_passed() -> None:
    assert CheckResult(command="c", exit_code=0, duration_s=1, output_tail="").passed
    assert not CheckResult(command="c", exit_code=1, duration_s=1, output_tail="").passed
    assert not CheckResult(command="c", exit_code=None, duration_s=1, output_tail="", timed_out=True).passed


# --- guard rails on the contract module itself ----------------------------------------------------------------


def _exported_models() -> list[type[BaseModel]]:
    return [
        obj
        for name in contracts.__all__
        if inspect.isclass(obj := getattr(contracts, name)) and issubclass(obj, BaseModel)
    ]


@pytest.mark.parametrize("model", _exported_models(), ids=lambda m: m.__name__)
def test_every_field_has_a_description(model: type[BaseModel]) -> None:
    missing = [name for name, field in model.model_fields.items() if not field.description]
    assert missing == []


@pytest.mark.parametrize("model", _exported_models(), ids=lambda m: m.__name__)
def test_json_schema_can_be_generated(model: type[BaseModel]) -> None:
    schema = TypeAdapter(model).json_schema()
    assert schema["type"] == "object"


def test_contracts_import_only_pydantic_and_stdlib() -> None:
    allowed_roots = {
        "__future__", "datetime", "enum", "typing", "collections", "pydantic", "base64", "binascii", "hashlib", "re"
    }  # fmt: skip
    package_dir = Path(contracts.__file__).parent
    for path in package_dir.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules = [node.module]
            else:
                continue
            for module in modules:
                ok = module.split(".")[0] in allowed_roots or module.startswith("codefactory.contracts")
                assert ok, f"{path.name} imports {module}"


# --- 1.1.0 additions (WS-3 R1, WS-1 hidden checks) ----------------------------------------------------------------


def test_contract_version_is_1_4() -> None:
    assert contracts.CONTRACT_VERSION == "1.11.0"


def test_answer_tasks_deliver_nothing() -> None:
    ok = TaskSpec.model_validate({"id": TASK_ID, "prompt": "Explain", "repo": _github(), "expect": "answer"})
    assert ok.expect == "answer" and ok.delivery.mode == "none"
    with pytest.raises(ValidationError, match="delivers nothing"):
        TaskSpec.model_validate(
            {"id": TASK_ID, "prompt": "p", "repo": _github(), "expect": "answer", "delivery": {"mode": "branch"}}
        )


# --- 1.2.0: profiles may only name CF_ variables; .env files are not copied into the sandbox ------------------------


@pytest.mark.parametrize("name", ["AWS_SECRET_ACCESS_KEY", "cf_vizhi_api_key", "CF_", "PATH", "CF_X;rm"])
def test_model_env_names_must_be_cf_variables(name: str) -> None:
    with pytest.raises(ValidationError):
        ModelRef(model="m", api_key_env=name)
    with pytest.raises(ValidationError):
        ModelRef(model="m", base_url_env=name)


def test_env_files_are_excluded_by_default() -> None:
    assert {".env", ".env.*"} <= set(LocalRepoSource(path="/r").exclude)


def test_model_prices_default_to_unknown_and_accept_zero() -> None:
    ref = ModelRef(model="m")
    assert (ref.input_cost_per_mtok, ref.output_cost_per_mtok) == (None, None)
    free = ModelRef(model="m", input_cost_per_mtok=0, output_cost_per_mtok=0)
    assert (free.input_cost_per_mtok, free.output_cost_per_mtok) == (0, 0)


def test_profile_yaml_shape_with_prices() -> None:
    profile = AgentProfile.model_validate(
        {"name": "default", "model": {"model": "m", "input_cost_per_mtok": 0.6, "output_cost_per_mtok": 2.4}}
    )
    assert profile.model.output_cost_per_mtok == 2.4


def test_hidden_checks_dir_is_optional() -> None:
    spec = TaskSpec(id=TASK_ID, prompt="p", repo=LocalRepoSource(path="/r"))
    assert spec.hidden_checks_dir is None
    assert contracts.HIDDEN_CHECKS_DIRNAME == ".cf-hidden"


# --- 1.3.0: GitHub sources, delivery, task records, network allowlist, the Superfill tool interface ---------------


def _github(**changes: object) -> dict[str, object]:
    return {"kind": "github", "repository": "acme/web", "user_id": "u1", "connection_id": "c1", **changes}


def test_github_task_with_pull_request_delivery_round_trips() -> None:
    spec = TaskSpec.model_validate(
        {"id": TASK_ID, "prompt": "p", "repo": _github(base_branch="main"), "delivery": {"mode": "pull_request"}}
    )
    assert spec.delivery.require_approval and spec.delivery.require_checks_pass
    assert TaskSpec.model_validate_json(spec.model_dump_json()) == spec


def test_delivery_needs_a_github_source() -> None:
    with pytest.raises(ValidationError, match="GitHub"):
        TaskSpec.model_validate(
            {"id": TASK_ID, "prompt": "p", "repo": {"kind": "local", "path": "/r"}, "delivery": {"mode": "branch"}}
        )


@pytest.mark.parametrize("branch", ["a..b", "/x", "x/", "x.lock", "-x", ".x", "a//b", "with space", "a~1"])
def test_bad_branch_names_are_rejected(branch: str) -> None:
    with pytest.raises(ValidationError):
        contracts.GitHubRepoSource.model_validate(_github(base_branch=branch))


@pytest.mark.parametrize("repository", ["acme", "acme/web/x", "-acme/web", "acme/we b", "a" * 40 + "/web"])
def test_bad_repositories_are_rejected(repository: str) -> None:
    with pytest.raises(ValidationError):
        contracts.GitHubRepoSource.model_validate(_github(repository=repository))


def test_lifecycle_statuses_are_not_terminal() -> None:
    for status in ("queued", "awaiting_approval", "pushing"):
        assert not TaskStatus(status).is_terminal


def test_network_allowlist() -> None:
    policy = SandboxSpec.model_validate({"image": "i", "network": {"mode": "allowlist", "allow": ["github.com"]}})
    assert policy.network.allow == ["github.com"]


def test_tool_request_and_inputs() -> None:
    from codefactory.contracts import tools

    request = tools.ToolRequest.model_validate(
        {"callId": "c", "user": {"id": "u"}, "connectionId": "k", "chatId": "h", "input": {"task_id": "t"}}
    )
    assert (request.call_id, request.connection_id, request.chat_id) == ("c", "k", "h")
    created = tools.CreateTaskInput.model_validate({"repository": "acme/web", "task": "Add dark mode"})
    assert created.deliver == "pull_request" and created.require_approval
    with pytest.raises(ValidationError):
        tools.CreateTaskInput.model_validate({"repository": "acme/web", "task": "x", "checks": ["c"] * 11})
    assert set(tools.TOOL_INPUTS) == {
        "create_task",
        "explain_code",
        "run_app",
        "get_settings",
        "save_settings",
        "get_task",
        "list_tasks",
        "approve_task",
        "cancel_task",
        "resume_task",
        "get_preview",
        "register_machine",
        "list_machines",
        "revoke_machine",
    }
    ok = tools.ToolSuccess(summary="Queued.", card=tools.TaskCard(title="Add dark mode", status="queued"))
    assert ok.model_dump(mode="json", exclude_none=True)["card"] == {
        "kind": "task",
        "title": "Add dark mode",
        "status": "queued",
    }
    with pytest.raises(ValidationError):
        tools.ToolFailure(code="Bad Code", message="m")


# --- 1.9.0: live apps ---------------------------------------------------------------------------------------------


def _live(**over: object) -> contracts.LiveState:
    from datetime import UTC, datetime, timedelta

    now = datetime(2026, 12, 25, 10, 0, tzinfo=UTC)
    data: dict[str, object] = {
        "token": "a" * 24,
        "app": {"port": 5173, "title": "Portfolio", "sandbox_id": "c0ffee", "upstream_url": "http://127.0.0.1:55012"},
        "started_at": now,
        "expires_at": now + timedelta(minutes=30),
        "ends_at": now + timedelta(hours=3),
    }
    data.update(over)
    return contracts.LiveState.model_validate(data)


def test_a_live_app_is_active_until_idle_expiry_or_its_end_or_a_stop() -> None:
    from datetime import UTC, datetime, timedelta

    now = datetime(2026, 12, 25, 10, 0, tzinfo=UTC)
    live = _live()
    assert live.active(now)
    assert not live.active(now + timedelta(minutes=30))
    assert not _live(expires_at=now + timedelta(hours=5)).active(now + timedelta(hours=3))  # never past ends_at
    assert not _live(stopped_at=now).active(now)


def test_live_token_and_upstream_are_strict() -> None:
    for token in ("A" * 24, "a" * 23, "a" * 23 + "-", "a" * 65):
        with pytest.raises(ValidationError):
            _live(token=token)
    for upstream in ("https://127.0.0.1:1", "http://127.0.0.1:1/path", "file:///etc/passwd", "http://a b"):
        with pytest.raises(ValidationError):
            _live(app={"port": 1, "title": "x", "sandbox_id": "s", "upstream_url": upstream})


def test_a_task_card_without_a_live_app_looks_as_before() -> None:
    from codefactory.contracts.tools import LiveCard, TaskCard

    plain = TaskCard(title="t", status="succeeded")
    assert "live" not in plain.model_dump(mode="json")
    live = TaskCard(
        title="t",
        status="succeeded",
        live=LiveCard(
            url="https://x.live.example.com/", title="Portfolio", port=5173, expires_at="2026-12-25T10:30:00Z"
        ),
    )
    assert live.model_dump(mode="json")["live"]["port"] == 5173
