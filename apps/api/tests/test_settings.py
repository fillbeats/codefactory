"""Each user's settings on Superfill's plugin page (D-38): get_settings, save_settings, and new tasks using them."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from structlog.testing import capture_logs

from codefactory.api.app import create_app
from codefactory.contracts import ErrorInfo, TaskStatus
from codefactory.core import Settings
from codefactory.store import MemoryTaskStore

from .conftest import SECRET, Superfill
from .test_tools import CREATE, result


def profile(directory: Path, name: str, *, model: str, budget: float, seconds: int) -> None:
    (directory / f"{name}.yaml").write_text(
        f"name: {name}\nmodel:\n  model: {model}\n  base_url_env: CF_X_URL\n  api_key_env: CF_X_KEY\n"
        f"limits:\n  max_iterations: 100\n  max_budget_usd: {budget}\n  max_wall_seconds: {seconds}\n"
    )


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    """This server: two usable profiles (and a mock that is never offered), a $25 cap."""
    profile(tmp_path, "claude-acp", model="acp-opus", budget=5.0, seconds=2400)
    profile(tmp_path, "fast", model="acp-sonnet", budget=2.0, seconds=900)
    profile(tmp_path, "mock", model="mock-coder", budget=1.0, seconds=300)
    return Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        superfill_secret=SecretStr(SECRET),
        github_git_url="https://github.com",
        profiles_dir=tmp_path,
        default_profile="claude-acp",
        user_max_budget_usd=25,
    )


DEFAULTS: dict[str, Any] = {
    "require_approval": True,
    "deliver": "pull_request",
    "default_checks": [],
    "profile": "claude-acp",
    "max_budget_usd": 5,
    "max_minutes": 40,
    "live_enabled": True,
    "live_idle_minutes": 30,
}


async def test_a_new_user_gets_the_form_with_the_defaults(superfill: Superfill) -> None:
    got = await superfill.ok("get_settings", {}, connection_id=None)  # no GitHub connection needed
    form = got["data"]
    assert form["values"] == DEFAULTS and form["updated_at"] is None
    fields = {f["key"]: f for f in form["fields"]}
    assert list(fields) == list(DEFAULTS)
    assert [f["group"] for f in form["fields"]] == ["Pull requests"] * 3 + ["Agent"] * 3 + ["Live apps"] * 2
    assert fields["max_budget_usd"] == {
        "key": "max_budget_usd",
        "group": "Agent",
        "label": "Budget per task",
        "help": "A task stops when its model cost reaches this; its work is saved and it can be resumed.",
        "type": "number",
        "default": 5,
        "min": 1,
        "max": 25,
        "step": 1,
        "unit": "$",
    }
    assert [o["value"] for o in fields["profile"]["options"]] == ["claude-acp", "fast"]
    assert "options" not in fields["require_approval"] and "min" not in fields["require_approval"]


async def test_saving_checks_every_value_keeps_the_others_and_null_resets(
    superfill: Superfill, store: MemoryTaskStore
) -> None:
    saved = await superfill.ok("save_settings", {"values": {"max_budget_usd": 12, "default_checks": ["npm test"]}})
    assert saved["summary"] == "Settings saved."
    assert saved["data"]["values"] == {**DEFAULTS, "max_budget_usd": 12, "default_checks": ["npm test"]}
    assert saved["data"]["updated_at"] is not None
    assert (await superfill.ok("get_settings", {}))["data"]["values"]["max_budget_usd"] == 12

    bad = await superfill.fail("save_settings", {"values": {"deliver": "branch", "max_budget_usd": 100}})
    assert bad["code"] == "invalid_settings" and bad["message"] == "Budget per task: must be at most 25"
    unknown = await superfill.fail("save_settings", {"values": {"budget": 10}})
    assert unknown["code"] == "invalid_settings" and "no such setting" in unknown["message"]
    assert (await store.get_user_settings("user-a"))[0] == {"max_budget_usd": 12, "default_checks": ["npm test"]}

    reset = await superfill.ok("save_settings", {"values": {"max_budget_usd": None}})
    assert reset["data"]["values"]["max_budget_usd"] == 5 and reset["data"]["values"]["default_checks"] == ["npm test"]
    # Another user's settings are their own.
    assert (await superfill.ok("get_settings", {}, user="user-b"))["data"]["values"] == DEFAULTS


async def test_a_new_coding_task_uses_the_users_settings(superfill: Superfill, store: MemoryTaskStore) -> None:
    await superfill.ok(
        "save_settings",
        {
            "values": {
                "require_approval": False,
                "deliver": "branch",
                "default_checks": ["npm test", "npm run build"],
                "profile": "fast",
                "max_budget_usd": 12,
                "max_minutes": 60,
            }
        },
    )
    # Superfill sends the built-in defaults with every call: those are replaced by the user's settings.
    sent: dict[str, Any] = {**CREATE, "deliver": "pull_request", "require_approval": True, "checks": []}
    task_id = (await superfill.ok("create_task", sent))["data"]["task_id"]
    spec = (await store.get_task(task_id)).spec  # type: ignore[union-attr]
    assert (spec.delivery.mode, spec.delivery.require_approval) == ("branch", False)
    assert spec.checks == ["npm test", "npm run build"]
    assert spec.profile == "fast"
    assert (spec.limits.max_budget_usd, spec.limits.max_wall_seconds) == (12, 3600)


async def test_what_the_model_chose_for_one_task_wins(superfill: Superfill, store: MemoryTaskStore) -> None:
    await superfill.ok("save_settings", {"values": {"default_checks": ["npm test"], "deliver": "branch"}})
    task_id = (await superfill.ok("create_task", {**CREATE, "checks": ["pytest -q"], "require_approval": False}))[
        "data"
    ]["task_id"]
    spec = (await store.get_task(task_id)).spec  # type: ignore[union-attr]
    assert spec.checks == ["pytest -q"]
    assert spec.delivery.require_approval is False  # the user's default is True; the model asked not to wait
    assert spec.delivery.mode == "branch"


async def test_a_task_with_a_public_note_always_waits_for_approval(
    superfill: Superfill, store: MemoryTaskStore
) -> None:
    await superfill.ok("save_settings", {"values": {"require_approval": False}})
    for asked in (True, False):
        sent = {**CREATE, "require_approval": asked, "public_note": "Security hardening", "task": f"fix {asked}"}
        task_id = (await superfill.ok("create_task", sent))["data"]["task_id"]
        spec = (await store.get_task(task_id)).spec  # type: ignore[union-attr]
        assert spec.delivery.require_approval is True


async def test_questions_and_live_runs_use_the_profile_and_limits(superfill: Superfill, store: MemoryTaskStore) -> None:
    await superfill.ok("save_settings", {"values": {"profile": "fast", "max_budget_usd": 3, "max_minutes": 15}})
    for tool, payload in (("explain_code", {"repository": "acme/web"}), ("run_app", {"repository": "acme/web"})):
        task_id = (await superfill.ok(tool, payload))["data"]["task_id"]
        spec = (await store.get_task(task_id)).spec  # type: ignore[union-attr]
        assert (spec.profile, spec.limits.max_budget_usd, spec.limits.max_wall_seconds) == ("fast", 3, 900), tool


async def test_a_resumed_task_gets_the_users_profile_and_budget_now(
    superfill: Superfill, store: MemoryTaskStore
) -> None:
    task_id = (await superfill.ok("create_task", CREATE))["data"]["task_id"]
    stopped = result(task_id).model_copy(update={"status": TaskStatus.budget_exceeded, "delivery": None})
    await store.update_task(
        task_id,
        status=TaskStatus.budget_exceeded,
        result=stopped,
        error=ErrorInfo(code="budget_exceeded", message="The cost budget for this task was reached."),
    )
    first = (await store.get_task(task_id)).spec  # type: ignore[union-attr]
    assert (first.profile, first.limits.max_budget_usd) == ("claude-acp", 5)
    # The user raises the budget and switches the model on the plugin page, then resumes: both apply (a resume used
    # to keep the old profile, so switching from Claude to Codex did not reach the resumed task).
    await superfill.ok("save_settings", {"values": {"max_budget_usd": 15, "profile": "fast"}})
    resumed = await superfill.ok("resume_task", {"task_id": task_id})
    spec = (await store.get_task(resumed["data"]["task_id"])).spec  # type: ignore[union-attr]
    assert spec.resume_from == task_id
    assert spec.profile == "fast"  # the model picked on the plugin page, not the one the task started with
    assert (spec.limits.max_budget_usd, spec.limits.max_wall_seconds) == (15, 2400)


async def test_a_task_card_names_the_coding_agent_it_runs_on(superfill: Superfill, settings: Settings) -> None:
    """The chat's badge shows the chat assistant's model (Claude); users took it for the model their tasks ran on.
    The task card now says which coding agent (profile) runs the task, by its plugin-page name."""
    (settings.profiles_dir / "fast.yaml").write_text(
        (settings.profiles_dir / "fast.yaml").read_text().replace("name: fast\n", "name: fast\nlabel: Fast One\n")
    )
    await superfill.ok("save_settings", {"values": {"profile": "fast"}})
    created = await superfill.ok("create_task", CREATE)
    assert created["card"]["agent"] == "Fast One"


def test_a_default_profile_that_cannot_be_used_is_said_at_the_start(settings: Settings) -> None:
    """A mistyped CF_DEFAULT_PROFILE sent every task to the first profile by name, and nothing said so."""
    with capture_logs() as said:
        create_app(settings, MemoryTaskStore())
        create_app(settings.model_copy(update={"default_profile": "clade-acp"}), MemoryTaskStore())
    assert [(e["wanted"], e["used"]) for e in said if e["event"] == "default_profile_not_usable"] == [
        ("clade-acp", "claude-acp")
    ]
