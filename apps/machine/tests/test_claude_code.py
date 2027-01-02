"""Claude Code as the whole agent on this computer (D-104): only when the user asks, with the credential they chose."""

from __future__ import annotations

import pytest

from codefactory.core import ConfigError
from codefactory.machine import cli
from codefactory.machine.claude import ClaudeCredential, credential

ENV = {"ANTHROPIC_API_KEY": "key-" + "k" * 30, "CLAUDE_CODE_OAUTH_TOKEN": "sub-" + "s" * 30}


@pytest.fixture(autouse=True)
def _host(monkeypatch: pytest.MonkeyPatch) -> None:
    def bind_host(*, needs_node: bool = True) -> str:
        return "127.0.0.1"

    def outside() -> bool:
        return False

    async def bridge_command(root: object, environ: object) -> tuple[str, ...]:
        return ("node", "bridge.js")

    monkeypatch.setattr(cli, "bridge_command", bridge_command)
    monkeypatch.setattr(cli, "bind_host", bind_host)
    monkeypatch.setattr(cli, "in_isolated_container", outside)


def _auth(found: ClaudeCredential | None) -> str | None:
    return found.auth if found else None


def test_an_empty_variable_is_no_credential() -> None:
    assert credential("api_key", {"ANTHROPIC_API_KEY": "  "}) is None
    assert "key-" not in repr(credential("api_key", ENV))


async def test_nothing_is_used_unless_asked_for() -> None:
    assert await cli._claude(False, False, "docker", ENV) == (None, None)  # pyright: ignore[reportPrivateUsage]


async def test_the_key_and_the_subscription_are_each_their_own_choice() -> None:
    host, code = await cli._claude(False, True, "docker", ENV)  # pyright: ignore[reportPrivateUsage]
    assert host is None and code is not None and _auth(code.credential) == "api_key"
    only_subscription = {"CLAUDE_CODE_OAUTH_TOKEN": ENV["CLAUDE_CODE_OAUTH_TOKEN"]}
    host, code = await cli._claude(True, False, "docker", only_subscription)  # pyright: ignore[reportPrivateUsage]
    assert host == "127.0.0.1" and code is not None and _auth(code.credential) == "subscription"
    # --use-claude-login without a setup token is what it was before: the Beats agent's model only
    host, code = await cli._claude(True, False, "docker", {})  # pyright: ignore[reportPrivateUsage]
    assert host == "127.0.0.1" and code is None


async def test_the_subscription_comes_with_the_warning(capsys: pytest.CaptureFixture[str]) -> None:
    await cli._claude(True, False, "docker", {})  # pyright: ignore[reportPrivateUsage]
    said = "".join(capsys.readouterr())
    assert "risk to your Claude account" in " ".join(said.split())


@pytest.mark.parametrize(
    ("login", "key", "mode", "env", "code"),
    [
        (False, True, "host", ENV, "claude_needs_docker_mode"),
        (False, True, "docker", {}, "claude_key_missing"),
        (True, True, "docker", ENV, "claude_choose_one"),
    ],
)
async def test_what_cannot_be_done_is_said(login: bool, key: bool, mode: str, env: dict[str, str], code: str) -> None:
    with pytest.raises(ConfigError) as refused:
        await cli._claude(login, key, mode, env)  # pyright: ignore[reportPrivateUsage, reportArgumentType]
    assert refused.value.code == code


def test_the_credential_is_never_passed_into_a_task() -> None:
    cli._no_credential_passed(False, ENV)  # pyright: ignore[reportPrivateUsage]
    for name in ENV:
        with pytest.raises(ConfigError, match="would give tasks your Claude credential") as error:
            cli._no_credential_passed(True, {name: ENV[name]})  # pyright: ignore[reportPrivateUsage]
        assert ENV[name] not in str(error.value)
