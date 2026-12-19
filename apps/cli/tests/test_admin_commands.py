from __future__ import annotations

import pytest
from typer.testing import CliRunner

from codefactory.cli import main as cli_main
from codefactory.cli.testing import FakeProfiles, FakeSandbox, FakeSandboxes, FakeServices, expires
from codefactory.contracts import AgentProfile, Limits, ModelRef


@pytest.fixture
def services(monkeypatch: pytest.MonkeyPatch) -> FakeServices:
    fake = FakeServices(
        profiles_=FakeProfiles(
            [
                AgentProfile(
                    name="default",
                    model=ModelRef(model="code-model", input_cost_per_mtok=0.5, output_cost_per_mtok=1.5),
                ),
                AgentProfile(name="cheap", model=ModelRef(model="small"), limits=Limits(max_budget_usd=None)),
            ]
        ),
        sandboxes_=FakeSandboxes(
            [
                FakeSandbox(id="aaaa1111bbbb2222", task_id="task-1", expires_at=expires(30)),
                FakeSandbox(id="aaaa3333", task_id="task-2", expires_at=expires(-5)),
                FakeSandbox(id="cccc4444", task_id=None, owner="worker", expires_at=None),
            ]
        ),
    )
    monkeypatch.setattr(cli_main, "load_services", lambda _settings: fake)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    return fake


def invoke(*args: str):  # type: ignore[no-untyped-def]
    return CliRunner().invoke(cli_main.app, list(args))


def test_profiles_table(services: FakeServices) -> None:
    result = invoke("profiles")
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert lines[0].split() == ["PROFILE", "MODEL", "$/MTOK", "IN/OUT", "STEPS", "BUDGET", "MINUTES"]
    assert lines[1].split() == ["default", "code-model", "0.5/1.5", "200", "$2", "30"]
    assert lines[2].split() == ["cheap", "small", "–", "200", "none", "30"]


def test_sandbox_ls(services: FakeServices) -> None:
    result = invoke("sandbox", "ls")
    assert result.exit_code == 0
    assert "aaaa1111bbbb" in result.stdout
    assert "expired 5 min ago" in result.stdout
    only_worker = invoke("sandbox", "ls", "--owner", "worker")
    assert "cccc4444" in only_worker.stdout and "aaaa1111" not in only_worker.stdout


def test_sandbox_rm_by_unique_prefix(services: FakeServices) -> None:
    result = invoke("sandbox", "rm", "aaaa1")
    assert result.exit_code == 0
    assert services.sandboxes_.destroyed == ["aaaa1111bbbb2222"]


def test_sandbox_rm_ambiguous_prefix(services: FakeServices) -> None:
    result = invoke("sandbox", "rm", "aaaa")
    assert result.exit_code == 2
    assert "matches 2 sandboxes" in result.stderr
    assert services.sandboxes_.destroyed == []


def test_sandbox_rm_missing_is_not_an_error(services: FakeServices) -> None:
    result = invoke("sandbox", "rm", "zzzz")
    assert result.exit_code == 0
    assert "already gone" in result.stderr


def test_sandbox_rm_expired(services: FakeServices) -> None:
    assert invoke("sandbox", "rm", "--expired").exit_code == 0
    assert services.sandboxes_.destroyed == ["aaaa3333"]


def test_sandbox_rm_all(services: FakeServices) -> None:
    assert invoke("sandbox", "rm", "--all").exit_code == 0
    assert sorted(services.sandboxes_.destroyed) == ["aaaa1111bbbb2222", "aaaa3333", "cccc4444"]


@pytest.mark.parametrize("args", [(), ("x", "--all"), ("--expired", "--all")])
def test_sandbox_rm_needs_exactly_one_selector(services: FakeServices, args: tuple[str, ...]) -> None:
    result = invoke("sandbox", "rm", *args)
    assert result.exit_code == 2
    assert services.sandboxes_.destroyed == []


def test_doctor_exit_code_reflects_failures(services: FakeServices) -> None:
    result = invoke("doctor")  # no Vizhi settings in the isolated environment
    assert result.exit_code == 1
    assert "CF_VIZHI_BASE_URL and CF_VIZHI_API_KEY not set" in result.stdout


def test_missing_components_name_the_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr("codefactory.runner.ProfileStore")  # real services, as if WS-3's runner were not installed
    result = invoke("profiles")
    assert result.exit_code == 2
    assert "WS-3" in result.stderr
