"""Each user's settings (D-38): the fields, how values are checked, and the values in force."""

from __future__ import annotations

from pathlib import Path

import pytest

from codefactory.core import Settings
from codefactory.core.user_settings import (
    SettingsError,
    apply_changes,
    check_value,
    live_choice,
    profile_facts,
    resolve,
    settings_fields,
    typed,
)


def profile(directory: Path, name: str, *, model: str = "acp-opus", budget: float = 5.0, seconds: int = 2400) -> None:
    (directory / f"{name}.yaml").write_text(
        f"name: {name}\nmodel:\n  model: {model}\n  base_url_env: CF_X_URL\n  api_key_env: CF_X_KEY\n"
        f"limits:\n  max_iterations: 100\n  max_budget_usd: {budget}\n  max_wall_seconds: {seconds}\n"
    )


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    profile(tmp_path, "claude-acp", budget=5.0, seconds=2400)
    profile(tmp_path, "fast", model="acp-sonnet", budget=2.0, seconds=900)
    profile(tmp_path, "mock", model="mock-coder")  # a test double: never offered
    profile(tmp_path, "vizhi", model="SET-ME-coding-model")  # a placeholder model: never offered
    (tmp_path / "broken.yaml").write_text("name: [unclosed")  # a broken file is left out, not fatal
    (tmp_path / "renamed.yaml").write_text((tmp_path / "fast.yaml").read_text())  # name must match the file
    return Settings(_env_file=None, profiles_dir=tmp_path, default_profile="claude-acp", user_max_budget_usd=25)  # pyright: ignore[reportCallIssue]


def fields_for(settings: Settings):
    return settings_fields(settings, profile_facts(settings))


def test_the_fields_offer_this_servers_usable_profiles_and_its_defaults(settings: Settings) -> None:
    facts = profile_facts(settings)
    assert facts.names == ("claude-acp", "fast")
    assert (facts.default, facts.budget_usd, facts.minutes) == ("claude-acp", 5.0, 40)
    fields = {f.key: f for f in fields_for(settings)}
    assert list(fields) == [
        "require_approval",
        "deliver",
        "default_checks",
        "profile",
        "max_budget_usd",
        "max_minutes",
        "live_enabled",
        "live_idle_minutes",
    ]
    assert [o.value for o in fields["profile"].options] == ["claude-acp", "fast"]
    budget = fields["max_budget_usd"]
    assert (budget.default, budget.min, budget.max, budget.unit, budget.group) == (5, 1, 25, "$", "Agent")
    assert resolve(list(fields.values()), {}) == {
        "require_approval": True,
        "deliver": "pull_request",
        "default_checks": [],
        "profile": "claude-acp",
        "max_budget_usd": 5,
        "max_minutes": 40,
        "live_enabled": True,
        "live_idle_minutes": 30,
    }


def test_the_mock_is_used_where_the_operator_made_it_the_default(settings: Settings) -> None:
    """It was left out, and every task went to the first profile by name, set up or not."""
    assert "mock" not in profile_facts(settings).names
    trial = profile_facts(settings.model_copy(update={"default_profile": "mock"}))
    assert trial.default == "mock" and "mock" in trial.names


def test_a_missing_default_profile_falls_back_to_the_first_usable_one(settings: Settings) -> None:
    other = settings.model_copy(update={"default_profile": "gone"})
    facts = profile_facts(other)
    assert (facts.default, facts.budget_usd, facts.minutes) == ("claude-acp", 5.0, 40)


def test_values_are_checked_against_their_field(settings: Settings) -> None:
    f = {x.key: x for x in fields_for(settings)}
    assert check_value(f["max_budget_usd"], 10) == 10
    assert check_value(f["max_budget_usd"], 12.5) == 12.5
    for bad, reason in (
        ((f["max_budget_usd"], 0), "at least 1"),
        ((f["max_budget_usd"], 26), "at most 25"),
        ((f["max_budget_usd"], True), "a number"),
        ((f["max_budget_usd"], "10"), "a number"),
        ((f["max_budget_usd"], float("nan")), "a number"),
        ((f["require_approval"], "yes"), "on or off"),
        ((f["deliver"], "merge"), "one of pull_request, branch"),
        ((f["profile"], "mock"), "one of claude-acp, fast"),
        ((f["default_checks"], "npm test"), "a list"),
        ((f["default_checks"], ["npm test", 3]), "every item must be text"),
        ((f["default_checks"], ["x" * 501]), "at most 500 characters"),
        ((f["default_checks"], ["npm test\nrm -rf /"]), "one line"),
        ((f["default_checks"], [f"c{i}" for i in range(11)]), "at most 10 items"),
    ):
        with pytest.raises(SettingsError, match=reason) as caught:
            check_value(*bad)
        assert str(caught.value).startswith(bad[0].label + ": ")
    # Lists are trimmed, blank and repeated items dropped.
    assert check_value(f["default_checks"], [" npm test ", "", "npm test", "npm run build"]) == [
        "npm test",
        "npm run build",
    ]


def test_changes_keep_other_values_and_null_goes_back_to_the_default(settings: Settings) -> None:
    fields = fields_for(settings)
    stored = apply_changes(fields, {}, {"max_budget_usd": 10, "live_enabled": False})
    assert stored == {"max_budget_usd": 10, "live_enabled": False}
    stored = apply_changes(fields, stored, {"max_budget_usd": None, "deliver": "branch"})
    assert stored == {"live_enabled": False, "deliver": "branch"}
    with pytest.raises(SettingsError, match="no such setting"):
        apply_changes(fields, stored, {"max_budget": 10})
    with pytest.raises(SettingsError):
        apply_changes(fields, stored, {"deliver": "pull_request", "max_minutes": 1000})  # one wrong: none applied


def test_saved_values_that_are_no_longer_valid_fall_back_to_the_default(settings: Settings) -> None:
    fields = fields_for(settings)
    values = resolve(fields, {"profile": "deleted-profile", "max_budget_usd": 100, "max_minutes": 60, "junk": 1})
    assert (values["profile"], values["max_budget_usd"], values["max_minutes"]) == ("claude-acp", 5, 60)
    assert "junk" not in values
    prefs = typed(values)
    assert (prefs.profile, prefs.max_budget_usd, prefs.max_minutes, prefs.require_approval) == (
        "claude-acp",
        5.0,
        60,
        True,
    )


def test_live_choice_reads_only_the_live_settings() -> None:
    assert live_choice({}, default_idle_s=1800) == (True, 1800)
    assert live_choice({"live_enabled": False, "live_idle_minutes": 10}, default_idle_s=1800) == (False, 600)
    assert live_choice({"live_idle_minutes": 1000}, default_idle_s=1800) == (True, 1800)  # out of range: the default
    assert live_choice({"live_idle_minutes": True}, default_idle_s=1800) == (True, 1800)


def test_the_operator_limits_which_profiles_users_may_choose(settings: Settings) -> None:
    """A profile this deployment cannot run (Vizhi without Vizhi, OpenCode without its bridge) must not be offered."""
    profile(settings.profiles_dir, "opencode-acp", model="opencode/big-pickle")
    assert "opencode-acp" in profile_facts(settings).names
    limited = settings.model_copy(update={"user_profiles": ["claude-acp", "fast"]})
    assert profile_facts(limited).names == ("claude-acp", "fast")
    only_fast = settings.model_copy(update={"user_profiles": ["fast"]})
    assert profile_facts(only_fast).names == ("fast",)
    assert profile_facts(only_fast).default == "fast"  # the default must be one the user may choose


def test_the_profile_choice_shows_each_profiles_label(settings: Settings) -> None:
    (settings.profiles_dir / "codex-acp.yaml").write_text(
        "name: codex-acp\nlabel: GPT-6 Luna · Codex CLI\nmodel:\n  model: acp-gpt-6-luna\n"
        "  base_url_env: CF_X_URL\n  api_key_env: CF_X_KEY\n"
    )
    facts = profile_facts(settings)
    field = next(f for f in settings_fields(settings, facts) if f.key == "profile")
    labels = {o.value: o.label for o in field.options}
    assert labels["codex-acp"] == "GPT-6 Luna · Codex CLI"
    assert labels["claude-acp"] == "claude-acp"  # no label: the name


@pytest.mark.parametrize("value", [10**400, -(10**400), 1e300, float("nan"), float("inf"), float("-inf"), True, "5"])
def test_a_number_no_setting_can_have_is_refused(settings: Settings, value: object) -> None:
    """10**400 fits in no float: converting it was an internal error."""
    numbers = [f for f in settings_fields(settings, profile_facts(settings)) if f.type == "number"]
    assert numbers
    for field in numbers:
        with pytest.raises(SettingsError):
            check_value(field, value)
