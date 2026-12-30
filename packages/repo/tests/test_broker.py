"""SuperfillBroker: the request it sends, the token it returns, and every error mapping (httpx MockTransport)."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest
from pydantic import SecretStr

from codefactory.core import ConfigError, RepoError, Settings
from codefactory.repo import GitTokenProvider, SuperfillBroker

SERVICE_TOKEN = "svc-token-for-tests-only"  # noqa: S105 - test value
ISSUED = "ghs_issuedtokenfortestsonly000000000000"


def broker(handler: httpx.MockTransport) -> SuperfillBroker:
    return SuperfillBroker(
        base_url="https://superfill.test/", service_token=SecretStr(SERVICE_TOKEN), transport=handler
    )


async def ask(b: GitTokenProvider, access: str = "pull") -> object:
    return await b.repo_token(user_id="u-1", connection_id="c-1", repository="acme/web", access=access)  # type: ignore[arg-type]


async def test_sends_the_documented_request_and_parses_the_token() -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200, json={"token": ISSUED, "expiresAt": "2026-12-20T13:00:00.000Z", "installationId": 42}
        )

    token = await broker(httpx.MockTransport(handle)).repo_token(
        user_id="u-1", connection_id="c-1", repository="acme/web", access="push"
    )
    assert token.token.get_secret_value() == ISSUED
    assert token.expires_at == datetime(2026, 12, 20, 13, 0, tzinfo=UTC)
    assert ISSUED not in repr(token)
    (request,) = seen
    assert request.method == "POST"
    assert str(request.url) == "https://superfill.test/api/internal/github/token"
    assert request.headers["authorization"] == f"Bearer {SERVICE_TOKEN}"
    assert json.loads(request.content) == {
        "userId": "u-1",
        "connectionId": "c-1",
        "repository": "acme/web",
        "access": "push",
    }


@pytest.mark.parametrize(
    ("status", "body", "code", "retryable"),
    [
        (401, {"error": "unauthorized"}, "github_not_configured", False),
        (404, {"error": "not_found"}, "github_not_configured", False),
        (403, {"error": "not_connected"}, "not_connected", False),
        (403, {"error": "repo_not_installed"}, "repo_not_installed", False),
        (403, {"error": "something_else"}, "repo_forbidden", False),
        (409, {"error": "needs_reauth"}, "not_connected", False),
        (409, {"error": "suspended"}, "not_connected", False),
        (409, {"error": "not_configured"}, "github_not_configured", False),
        (400, {"error": "invalid_request"}, "broker_rejected", False),
        (500, {"error": "internal_error"}, "broker_unavailable", True),
        (503, "not json", "broker_unavailable", True),
        (429, {}, "broker_unavailable", True),
    ],
)
async def test_error_mapping(status: int, body: object, code: str, retryable: bool) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if isinstance(body, str):
            return httpx.Response(status, text=body)
        return httpx.Response(status, json=body)

    with pytest.raises(RepoError) as caught:
        await ask(broker(httpx.MockTransport(handle)))
    assert caught.value.code == code
    assert caught.value.retryable is retryable
    assert SERVICE_TOKEN not in caught.value.message


async def test_transport_errors_are_retryable() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out", request=request)

    with pytest.raises(RepoError) as caught:
        await ask(broker(httpx.MockTransport(handle)))
    assert (caught.value.code, caught.value.retryable) == ("broker_unavailable", True)


@pytest.mark.parametrize(
    "body",
    [
        b'{"token": "", "expiresAt": "2026-12-20T13:00:00Z"}',
        b'{"token": "x"}',
        b'{"token": "x", "expiresAt": "soon"}',
        b'{"token": "x", "expiresAt": "2026-12-20T13:00:00"}',  # compared with our clock, that was a TypeError
        b'{"token": ["x"], "expiresAt": "2026-12-20T13:00:00Z"}',
        b'{"token": "x", "expiresAt": 5}',
        b"<html>",
        b"null",
        b"[" * 100_000,
    ],
)
async def test_malformed_answers(body: bytes) -> None:
    with pytest.raises(RepoError) as caught:
        await ask(broker(httpx.MockTransport(lambda r: httpx.Response(200, content=body))))
    assert caught.value.code == "broker_unavailable"


async def test_the_token_is_never_logged(capsys: pytest.CaptureFixture[str]) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"token": ISSUED, "expiresAt": "2026-12-20T13:00:00Z", "installationId": 1})

    await ask(broker(httpx.MockTransport(handle)))
    out = capsys.readouterr()
    assert ISSUED not in out.out + out.err
    assert SERVICE_TOKEN not in out.out + out.err


def test_from_settings_needs_url_and_token() -> None:
    with pytest.raises(ConfigError) as caught:
        SuperfillBroker.from_settings(Settings(_env_file=None))  # type: ignore[call-arg]
    assert caught.value.code == "github_not_configured"
    built = SuperfillBroker.from_settings(
        Settings(_env_file=None, superfill_url="https://sf.test", internal_service_token=SecretStr("t"))  # type: ignore[call-arg]
    )
    assert isinstance(built, SuperfillBroker)


def test_rejects_bad_configuration() -> None:
    with pytest.raises(ConfigError):
        SuperfillBroker(base_url="ftp://x", service_token=SecretStr("t"))
    with pytest.raises(ConfigError):
        SuperfillBroker(base_url="https://x", service_token=SecretStr(""))
