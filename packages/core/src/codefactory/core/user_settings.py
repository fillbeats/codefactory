"""Each user's Code Factory settings (contracts 1.9.0, D-38): the fields Superfill's plugin page shows, how a saved
value is checked, and the values in force (saved, else the default). Defined here, in one place, so the API (the
form, saving, new tasks) and the worker (live apps) read them alike, and a new setting needs no Superfill change.

The fields depend on this server: the profiles it has, the default profile's budget and time, the budget cap.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import yaml  # pyright: ignore[reportMissingTypeStubs]
from pydantic import ValidationError

from codefactory.contracts import AgentProfile, ModelRef
from codefactory.contracts.tools import SettingsField, SettingsOption, SettingsValue
from codefactory.core.settings import Settings

# Profiles that are not offered, unless one is the server's own default: test doubles, not models; and a model name
# still left as a placeholder (the same pattern as `cf doctor`'s check, plus "SET-ME", the README's own placeholder).
HIDDEN_PROFILES = frozenset({"mock"})
_PLACEHOLDER_MODEL = re.compile(r"change[_-]?me|set[_-]?me|placeholder|^<.*>$|^todo$|set[_-]?model", re.IGNORECASE)
VIZHI_URL_ENV, VIZHI_KEY_ENV = "CF_VIZHI_BASE_URL", "CF_VIZHI_API_KEY"
VIZHI_TOKEN_FIELD = "vizhi_token"  # noqa: S105 - the setting's name
DEFAULT_BUDGET_USD = 5.0
DEFAULT_MINUTES = 40


class SettingsError(ValueError):
    """A value the field does not accept. ``str()`` is safe to show the user: "<Label>: <reason>"."""


@dataclass(frozen=True, slots=True)
class ProfileFacts:
    """What the fields need to know about this server's profiles."""

    names: tuple[str, ...]  # usable profiles, sorted
    labels: dict[str, str]  # what users see for each (the profile's label, else its name)
    default: str
    budget_usd: float  # the default profile's max_budget_usd
    minutes: int  # the default profile's max_wall_seconds, in minutes
    vizhi: bool = False  # whether one of them is a model of Vizhi


def is_vizhi(model: ModelRef) -> bool:
    """Whether the model is called at Vizhi with the server's Vizhi key: a user's own token can take its place. Both
    are looked at, so that a token never goes to another address."""
    return (model.base_url_env, model.api_key_env) == (VIZHI_URL_ENV, VIZHI_KEY_ENV)


def read_profiles(directory: Path) -> dict[str, AgentProfile]:
    """The profiles in ``directory`` that load and validate; a broken file is left out, never fatal here."""
    found: dict[str, AgentProfile] = {}
    for path in sorted(directory.glob("*.yaml")):
        try:
            data: Any = yaml.safe_load(path.read_text(encoding="utf-8"))  # pyright: ignore[reportUnknownMemberType]
            profile = AgentProfile.model_validate(data)
        except (OSError, yaml.YAMLError, ValidationError):  # pyright: ignore[reportUnknownMemberType]
            continue
        if profile.name == path.stem:
            found[profile.name] = profile
    return found


def profile_facts(settings: Settings) -> ProfileFacts:
    profiles = {
        n: p
        for n, p in read_profiles(settings.profiles_dir).items()
        if (n not in HIDDEN_PROFILES or n == settings.default_profile)
        and not _PLACEHOLDER_MODEL.search(p.model.model)
        # The operator's list (CF_USER_PROFILES): only models this deployment can actually run (a Vizhi profile
        # without Vizhi, or OpenCode without its bridge, would fail every task started with it).
        and (not settings.user_profiles or n in settings.user_profiles)
    }
    names = tuple(sorted(profiles))
    default = settings.default_profile if settings.default_profile in profiles else (names[0] if names else "")
    chosen = profiles.get(default)
    budget = chosen.limits.max_budget_usd if chosen and chosen.limits.max_budget_usd else DEFAULT_BUDGET_USD
    minutes = max(5, round(chosen.limits.max_wall_seconds / 60)) if chosen else DEFAULT_MINUTES
    labels = {n: profiles[n].label or n for n in names}
    return ProfileFacts(
        names=names,
        labels=labels,
        default=default,
        budget_usd=float(budget),
        minutes=int(minutes),
        vizhi=any(is_vizhi(p.model) for p in profiles.values()),
    )


CLOUD = "cloud"
"""``run_on``: Code Factory's own workers (D-44)."""


def settings_fields(
    settings: Settings,
    facts: ProfileFacts,
    *,
    machines: Sequence[tuple[str, str]] = (),
    tokens: Mapping[str, str] | None = None,
) -> list[SettingsField]:
    """The settings, in the order Superfill shows them (grouped by ``group``). ``machines``: the user's machines as
    ``(id, name)``; with the machine gateway on, the form lets them choose where their tasks run (D-44). ``tokens``:
    how the tokens end that the user saved, by field (D-101); None: this server keeps none."""
    cap = float(settings.user_max_budget_usd)
    where: list[SettingsField] = []
    if settings.machine_public_url:
        where.append(
            SettingsField(
                key="run_on",
                group="Agent",
                label="Run tasks on",
                help="Code Factory's cloud, or one of your own computers running codefactory up (a task can still "
                "name another)."
                if settings.cloud_tasks
                else "Your tasks run on your own computers, while codefactory up runs there (a task can still name "
                "another).",
                type="select",
                default=CLOUD,
                options=[
                    SettingsOption(
                        value=CLOUD,
                        label="Code Factory cloud" if settings.cloud_tasks else "My computer that is connected",
                    ),
                    *(SettingsOption(value=machine_id, label=f"My machine: {name}") for machine_id, name in machines),
                ],
            )
        )
    own_token: list[SettingsField] = []
    # Without the model proxy a cloud task calls Vizhi with the server's key: the user's would be saved and not used.
    if tokens is not None and facts.vizhi and settings.vizhi_base_url and settings.model_proxy:
        saved = tokens.get(VIZHI_TOKEN_FIELD)
        own_token.append(
            SettingsField(
                key=VIZHI_TOKEN_FIELD,
                group="Agent",
                label="Your Vizhi token",
                help="Tasks that run on a Vizhi model are then charged to your own Vizhi project. It is stored "
                "encrypted and never shown again. Without one they use Code Factory's.",
                type="text",
                secret=True,
                saved=saved,
                max_length=200,
                pattern=r"vz_[A-Za-z0-9]+_[A-Za-z0-9_\-]{12,190}",
                placeholder=f"Saved ({saved}). Paste another to replace it." if saved else "vz_live_…",
            )
        )
    fields = [
        SettingsField(
            key="require_approval",
            group="Pull requests",
            label="Ask me before pushing",
            help="Code Factory waits for your approval before it pushes a change or opens a pull request.",
            type="boolean",
            default=True,
        ),
        SettingsField(
            key="deliver",
            group="Pull requests",
            label="Deliver a change as",
            type="select",
            default="pull_request",
            options=[
                SettingsOption(value="pull_request", label="Open a pull request"),
                SettingsOption(value="branch", label="Push a branch only"),
            ],
        ),
        SettingsField(
            key="default_checks",
            group="Pull requests",
            label="Checks to run",
            help="Commands that must pass before every push, unless a task names its own (for example npm test).",
            type="list",
            default=[],
            max_items=10,
            max_length=500,
            placeholder="npm test",
        ),
        SettingsField(
            key="profile",
            group="Agent",
            label="Model profile",
            help="Which agent profile (model) runs your tasks.",
            type="select",
            default=facts.default or None,
            options=[SettingsOption(value=n, label=facts.labels.get(n, n)) for n in facts.names],
        ),
        *own_token,
        SettingsField(
            key="max_budget_usd",
            group="Agent",
            label="Budget per task",
            help="A task stops when its model cost reaches this; its work is saved and it can be resumed.",
            type="number",
            default=_number(min(facts.budget_usd, cap)),
            min=1,
            max=cap,
            step=1,
            unit="$",
        ),
        SettingsField(
            key="max_minutes",
            group="Agent",
            label="Time per task",
            help="A task stops after this long; its work is saved and it can be resumed.",
            type="number",
            default=min(max(facts.minutes, 5), 120),
            min=5,
            max=120,
            step=5,
            unit="min",
        ),
        *where,
        SettingsField(
            key="live_enabled",
            group="Live apps",
            label="Keep a web app running after its task",
            help="You get a link to open and use the app the agent built, like a preview deployment.",
            type="boolean",
            default=True,
        ),
        SettingsField(
            key="live_idle_minutes",
            group="Live apps",
            label="Stop a live app after it is unused for",
            type="number",
            default=min(max(round(settings.live_idle_s / 60), 5), 120),
            min=5,
            max=120,
            step=5,
            unit="min",
        ),
    ]
    return fields


MAX_NUMBER = 1e15
"""Whole numbers up to here are exact as a float; a longer one from outside may not even fit in one."""


def _number(value: float) -> int | float:
    return int(value) if float(value).is_integer() else value


def check_value(field: SettingsField, value: Any) -> SettingsValue:
    """The value as stored, or ``SettingsError`` saying what is wrong with it."""

    def bad(reason: str) -> SettingsError:
        return SettingsError(f"{field.label}: {reason}")

    if field.type == "boolean":
        if not isinstance(value, bool):
            raise bad("must be on or off")
        return value
    if field.type == "number":
        if isinstance(value, bool) or not isinstance(value, int | float) or not -MAX_NUMBER <= value <= MAX_NUMBER:
            raise bad("must be a number")  # (NaN is not between them either)
        if field.min is not None and value < field.min:
            raise bad(f"must be at least {_number(field.min)}")
        if field.max is not None and value > field.max:
            raise bad(f"must be at most {_number(field.max)}")
        return _number(float(value))
    if field.type == "select":
        allowed = [o.value for o in field.options]
        if not isinstance(value, str) or value not in allowed:
            raise bad(f"must be one of {', '.join(allowed) or '(none available)'}")
        return value
    if field.type == "text":
        if not isinstance(value, str):
            raise bad("must be text")
        return _checked_text(field, value.strip(), bad)
    if not isinstance(value, list):
        raise bad("must be a list")
    items: list[str] = []
    for item in value:  # pyright: ignore[reportUnknownVariableType]
        if not isinstance(item, str):
            raise bad("every item must be text")
        text = _checked_text(field, item.strip(), bad)
        if text and text not in items:
            items.append(text)
    if field.max_items is not None and len(items) > field.max_items:
        raise bad(f"at most {field.max_items} items")
    return items


def _checked_text(field: SettingsField, text: str, bad: Any) -> str:
    if field.max_length is not None and len(text) > field.max_length:
        raise bad(f"at most {field.max_length} characters")
    if "\n" in text or "\r" in text or "\x00" in text:
        raise bad("must be one line")
    if field.pattern is not None and text and not re.fullmatch(field.pattern, text):
        raise bad("is not in the expected form")
    return text


def apply_changes(fields: list[SettingsField], stored: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
    """The stored values after ``changes``: checked, unknown keys refused, null resets a key to its default. Raises
    ``SettingsError`` on the first wrong value (nothing is changed then). Tokens go through ``split_tokens``."""
    by_key = {f.key: f for f in fields}
    out = {k: v for k, v in stored.items() if k in by_key}
    for key, value in changes.items():
        field = by_key.get(key)
        if field is None or field.secret:
            raise SettingsError(f"{key}: there is no such setting")
        if value is None:
            out.pop(key, None)
        else:
            out[key] = check_value(field, value)
    return out


def split_tokens(
    fields: list[SettingsField], changes: Mapping[str, Any]
) -> tuple[dict[str, Any], dict[str, str | None]]:
    """The changes without the tokens, which are never kept with the other values, and the tokens: checked, None to
    remove one. An empty text is left out: somebody typed and thought better of it."""
    secret = {f.key: f for f in fields if f.secret}
    tokens: dict[str, str | None] = {}
    for key, field in secret.items():
        if key not in changes:
            continue
        value = changes[key]
        checked = None if value is None else check_value(field, value)
        if checked != "":
            tokens[key] = cast("str | None", checked)
    return {k: v for k, v in changes.items() if k not in secret}, tokens


def resolve(fields: list[SettingsField], stored: dict[str, Any]) -> dict[str, SettingsValue]:
    """The values in force: each saved value that is still valid (a removed profile, a lowered cap: the default),
    else the field's default."""
    values: dict[str, SettingsValue] = {}
    for field in fields:
        value = field.default
        if field.key in stored and stored[field.key] is not None and not field.secret:
            try:
                value = check_value(field, stored[field.key])
            except SettingsError:
                value = field.default
        values[field.key] = value
    return values


@dataclass(frozen=True, slots=True)
class UserSettings:
    """The values in force, typed, for the code that applies them."""

    require_approval: bool
    deliver: str
    default_checks: tuple[str, ...]
    profile: str | None
    max_budget_usd: float
    max_minutes: int
    live_enabled: bool
    live_idle_minutes: int
    run_on: str = CLOUD


def typed(values: dict[str, SettingsValue]) -> UserSettings:
    checks = values.get("default_checks")
    return UserSettings(
        require_approval=values.get("require_approval") is not False,
        deliver=str(values.get("deliver") or "pull_request"),
        default_checks=tuple(checks) if isinstance(checks, list) else (),
        profile=str(values["profile"]) if values.get("profile") else None,
        max_budget_usd=float(values.get("max_budget_usd") or DEFAULT_BUDGET_USD),  # pyright: ignore[reportArgumentType]
        max_minutes=int(values.get("max_minutes") or DEFAULT_MINUTES),  # pyright: ignore[reportArgumentType]
        live_enabled=values.get("live_enabled") is not False,
        live_idle_minutes=int(values.get("live_idle_minutes") or 30),  # pyright: ignore[reportArgumentType]
        run_on=str(values.get("run_on") or CLOUD),
    )


def live_choice(stored: dict[str, Any], *, default_idle_s: float) -> tuple[bool, float]:
    """For the worker, which has no profiles at hand: whether the user keeps live apps, and their idle time in
    seconds. Only the two live settings are read, checked like on the form."""
    enabled = stored.get("live_enabled") is not False
    idle = stored.get("live_idle_minutes")
    if isinstance(idle, int | float) and not isinstance(idle, bool) and 5 <= idle <= 120:
        return enabled, float(idle) * 60
    return enabled, default_idle_s
