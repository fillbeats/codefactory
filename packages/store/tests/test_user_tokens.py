"""Users' own Vizhi tokens (D-101): sealed by the API, opened only by who has the other key, never mixed up."""

from __future__ import annotations

import pytest
from pydantic import SecretStr

from codefactory.contracts import ModelRef
from codefactory.core import ConfigError, Settings
from codefactory.store import MemoryTaskStore
from codefactory.store.user_tokens import (
    USER_SCOPE,
    VIZHI_TOKEN,
    TokenSealer,
    UserTokens,
    new_keys,
    sealer_from_settings,
    tokens_from_settings,
)

TOKEN = "vz_live_not-a-real-token-0001-ab12"  # noqa: S105 - made up
SMART = ModelRef(model="vizhi/auto")  # the default variables are Vizhi's


def pair() -> tuple[Settings, Settings]:
    """The settings of the API and of the worker."""
    private, public = new_keys()
    api = Settings(_env_file=None, user_tokens_public_key=public)  # pyright: ignore[reportCallIssue]
    worker = Settings(_env_file=None, user_tokens_public_key=public, user_tokens_key=SecretStr(private))  # pyright: ignore[reportCallIssue]
    return api, worker


def made(settings: Settings) -> TokenSealer:
    sealer = sealer_from_settings(settings)
    assert sealer is not None
    return sealer


async def test_the_api_saves_a_token_that_only_the_worker_can_read() -> None:
    api, worker = pair()
    store = MemoryTaskStore()
    sealer = made(api)
    await sealer.put(store, owner="ann", name=VIZHI_TOKEN, value=TOKEN)
    stored = (await store.get_secrets(owner="ann", repository=USER_SCOPE))[VIZHI_TOKEN]
    assert TOKEN[:-4].encode() not in stored
    assert await sealer.saved(store, owner="ann") == {VIZHI_TOKEN: "…ab12"}
    with pytest.raises(ConfigError) as half:
        tokens_from_settings(api, store)  # the API's settings open nothing
    assert half.value.code == "user_tokens_key_missing"
    tokens = tokens_from_settings(worker, store)
    assert tokens is not None
    key = await tokens.for_model("ann", SMART)
    assert key is not None and key.get_secret_value() == TOKEN
    await sealer.remove(store, owner="ann", name=VIZHI_TOKEN)
    assert await sealer.saved(store, owner="ann") == {}


async def test_a_token_belongs_to_one_user_and_one_address(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CF_VIZHI_API_KEY", "the-servers-key")
    api, worker = pair()
    store = MemoryTaskStore()
    await made(api).put(store, owner="ann", name=VIZHI_TOKEN, value=TOKEN)
    tokens = tokens_from_settings(worker, store)
    assert tokens is not None
    assert await tokens.for_model("bob", SMART) is None  # the server's
    # A model somewhere else never gets it, also not when only one of the two variables is Vizhi's.
    assert await tokens.for_model("ann", ModelRef(model="m", api_key_env="CF_ACP_BRIDGE_KEY")) is None
    assert await tokens.for_model("ann", ModelRef(model="m", base_url_env="CF_OTHER_URL")) is None
    # Ann's row copied to Bob's (somebody can write to the database): it does not open for him.
    sealed = (await store.get_secrets(owner="ann", repository=USER_SCOPE))[VIZHI_TOKEN]
    await store.put_secret(owner="bob", repository=USER_SCOPE, name=VIZHI_TOKEN, ciphertext=sealed)
    with pytest.raises(ConfigError) as moved:
        await tokens.for_model("bob", SMART)
    assert moved.value.code == "vizhi_token_unreadable" and "ab12" not in moved.value.message


async def test_a_saved_token_that_cannot_be_read_never_falls_back_to_the_servers_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CF_VIZHI_API_KEY", "the-servers-key")
    api, _ = pair()
    _, other = pair()
    store = MemoryTaskStore()
    await made(api).put(store, owner="ann", name=VIZHI_TOKEN, value=TOKEN)
    assert other.user_tokens_key is not None
    tokens = UserTokens(store, other.user_tokens_key)
    for stored in (None, b"", b"v1:ab12:", b"v2:whatever"):
        if stored is not None:
            await store.put_secret(owner="ann", repository=USER_SCOPE, name=VIZHI_TOKEN, ciphertext=stored)
        with pytest.raises(ConfigError) as unreadable:
            await tokens.for_model("ann", SMART)
        assert unreadable.value.code == "vizhi_token_unreadable"


async def test_without_a_key_of_the_server_the_user_is_told_to_add_theirs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CF_VIZHI_API_KEY", raising=False)
    _, worker = pair()
    tokens = tokens_from_settings(worker, MemoryTaskStore())
    assert tokens is not None
    with pytest.raises(ConfigError) as needed:
        await tokens.for_model("ann", SMART)
    assert needed.value.code == "vizhi_token_needed"


def test_half_or_mixed_up_keys_are_refused_at_the_start() -> None:
    store = MemoryTaskStore()
    (_, worker), (other, _) = pair(), pair()
    with pytest.raises(ConfigError) as differ:
        tokens_from_settings(worker.model_copy(update={"user_tokens_public_key": other.user_tokens_public_key}), store)
    assert differ.value.code == "user_tokens_keys_differ"
    with pytest.raises(ConfigError) as bad:
        sealer_from_settings(other.model_copy(update={"user_tokens_public_key": "replace-me"}))
    assert bad.value.code == "bad_user_tokens_key" and "replace-me" not in bad.value.message
    off = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]
    assert sealer_from_settings(off) is None and tokens_from_settings(off, store) is None


def test_an_empty_key_is_no_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Compose gives the API ``CF_USER_TOKENS_KEY: ""``, so that it never has the worker's; the API ended (D-83)."""
    monkeypatch.setenv("CF_USER_TOKENS_KEY", "")
    monkeypatch.setenv("CF_USER_TOKENS_PUBLIC_KEY", " ")
    off = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]
    assert sealer_from_settings(off) is None
    assert tokens_from_settings(off, MemoryTaskStore()) is None
    monkeypatch.setenv("CF_USER_TOKENS_PUBLIC_KEY", new_keys()[1])
    assert sealer_from_settings(Settings(_env_file=None)) is not None  # pyright: ignore[reportCallIssue]


def test_a_short_or_odd_token_shows_no_ending() -> None:
    api, worker = pair()
    sealer = made(api)
    assert worker.user_tokens_key is not None
    tokens = UserTokens(MemoryTaskStore(), worker.user_tokens_key)
    for value in ("short", "x" * 30 + ":é\n\0"):
        sealed = sealer.seal(value, owner="ann", name=VIZHI_TOKEN)
        assert sealed.startswith(b"v1::")
        assert tokens.open(sealed, owner="ann", name=VIZHI_TOKEN) == value
