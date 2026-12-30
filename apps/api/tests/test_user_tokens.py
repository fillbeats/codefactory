"""The "Your Vizhi token" setting (D-101): saved sealed, never sent back, never among the other settings or in a log."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import SecretStr
from structlog.testing import capture_logs

from codefactory.core import Settings
from codefactory.store import MemoryTaskStore
from codefactory.store.user_tokens import USER_SCOPE, VIZHI_TOKEN, UserTokens, new_keys

from .conftest import SECRET, Superfill
from .test_tools import CREATE

TOKEN = "vz_live_not-a-real-token-0001-ab12"  # noqa: S105 - made up
PRIVATE, PUBLIC = new_keys()
SMART = "name: smart\nmodel: {model: vizhi/auto}\n"
CLAUDE = "name: claude-acp\nmodel: {model: opus, base_url_env: CF_ACP_BRIDGE_URL, api_key_env: CF_ACP_BRIDGE_KEY}\n"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    (tmp_path / "smart.yaml").write_text(SMART)
    (tmp_path / "claude-acp.yaml").write_text(CLAUDE)
    return Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        superfill_secret=SecretStr(SECRET),
        github_git_url="https://github.com",
        profiles_dir=tmp_path,
        default_profile="smart",
        vizhi_base_url="https://vizhi.example",
        model_proxy=True,
        user_tokens_public_key=PUBLIC,
    )


async def field(superfill: Superfill, *, user: str = "user-a") -> dict[str, object] | None:
    form = (await superfill.ok("get_settings", {}, user=user))["data"]
    return next((f for f in form["fields"] if f["key"] == "vizhi_token"), None)


async def test_a_token_is_saved_sealed_and_never_sent_back(superfill: Superfill, store: MemoryTaskStore) -> None:
    empty = await field(superfill)
    assert empty is not None and empty["secret"] is True and "saved" not in empty
    with capture_logs() as logs:
        saved = await superfill.ok("save_settings", {"values": {"vizhi_token": f" {TOKEN} ", "max_budget_usd": 3}})
    form = saved["data"]
    shown = next(f for f in form["fields"] if f["key"] == "vizhi_token")
    assert shown["saved"] == "…ab12" and "…ab12" in shown["placeholder"]
    assert form["values"]["vizhi_token"] is None and form["values"]["max_budget_usd"] == 3
    values, _ = await store.get_user_settings("user-a")
    assert values == {"max_budget_usd": 3}  # the live gateway may read these
    assert TOKEN[:-4] not in json.dumps(saved) + str(logs)
    sealed = (await store.get_secrets(owner="user-a", repository=USER_SCOPE))[VIZHI_TOKEN]
    assert UserTokens(store, SecretStr(PRIVATE)).open(sealed, owner="user-a", name=VIZHI_TOKEN) == TOKEN
    other = await field(superfill, user="user-b")
    assert other is not None and "saved" not in other


async def test_other_settings_keep_it_an_empty_text_too_and_null_removes_it(superfill: Superfill) -> None:
    await superfill.ok("save_settings", {"values": {"vizhi_token": TOKEN}})
    for values in ({"max_budget_usd": 4}, {"vizhi_token": ""}, {"vizhi_token": "  ", "deliver": "branch"}):
        await superfill.ok("save_settings", {"values": values})
        kept = await field(superfill)
        assert kept is not None and kept["saved"] == "…ab12"
    await superfill.ok("save_settings", {"values": {"vizhi_token": None}})
    gone = await field(superfill)
    assert gone is not None and "saved" not in gone


async def test_nothing_is_saved_when_one_value_is_wrong_and_the_token_is_not_repeated(
    superfill: Superfill, store: MemoryTaskStore
) -> None:
    for values in (
        {"vizhi_token": "sk-somebody-elses-key-000000", "max_budget_usd": 3},
        {"vizhi_token": TOKEN, "max_budget_usd": 9999},
        {"vizhi_token": 12345},
        {"vizhi_token": TOKEN + "x" * 200},
        {"vizhi_token": f"{TOKEN}\nX-Header: 1"},
    ):
        failed = await superfill.fail("save_settings", {"values": values})
        assert failed["code"] == "invalid_settings"
        assert "somebody" not in failed["message"] and TOKEN not in failed["message"]
    assert await store.get_secrets(owner="user-a", repository=USER_SCOPE) == {}
    assert (await store.get_user_settings("user-a"))[0] == {}


async def test_a_task_does_not_carry_it(superfill: Superfill, store: MemoryTaskStore) -> None:
    await superfill.ok("save_settings", {"values": {"vizhi_token": TOKEN}})
    created = await superfill.ok("create_task", CREATE)
    record = await store.get_task(created["data"]["task_id"])
    assert record is not None and record.spec.profile == "smart"
    assert "ab12" not in record.model_dump_json() + json.dumps(created)


@pytest.mark.parametrize(
    "change",
    [
        {"user_tokens_public_key": None},  # the server keeps none
        {"model_proxy": False},  # it would be saved and not used
        {"vizhi_base_url": None},
        {"user_profiles": ["claude-acp"]},  # no Vizhi model to use it with
    ],
)
async def test_it_is_offered_only_where_it_is_used(
    settings: Settings, change: dict[str, object], store: MemoryTaskStore
) -> None:
    from codefactory.api.tools import ToolContext
    from codefactory.store.user_tokens import sealer_from_settings

    changed = settings.model_copy(update=change)
    ctx = ToolContext(store=store, git_url="", settings=changed, sealer=sealer_from_settings(changed))
    assert "vizhi_token" not in [f.key for f in await ctx.settings_fields("user-a")]
