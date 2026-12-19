"""``SuperfillBroker``: GitHub tokens from Superfill's connector broker (brief 02 §3 WS-G.1, ARCHITECTURE §7).

``POST {superfill_url}/api/internal/github/token`` with ``Authorization: Bearer <INTERNAL_SERVICE_TOKEN>`` and
``{userId, connectionId, repository, access}``; answers ``{token, expiresAt, installationId}``. Superfill checks that
the connection is the user's own and active and that its GitHub App installation covers the repository, then returns a
one-hour installation token narrowed to that repository.

Errors come back as ``{"error": <code>, "message": <text>}`` (Superfill's ``errorResponse``). Neither the service token
nor the issued token is ever logged or put in an error message.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

import httpx
from pydantic import SecretStr

from codefactory.core import ConfigError, RepoError, Settings, get_logger
from codefactory.repo.base import GitToken

log = get_logger(__name__)

TOKEN_PATH = "/api/internal/github/token"  # noqa: S105 - a URL path, not a secret
TIMEOUT_S = 15.0

# Superfill's own error codes (HTTP 403/409) that name a state of the user's connection.
_CONNECTION_CODES = {"not_connected", "needs_reauth", "suspended"}


class SuperfillBroker:
    """A ``GitTokenProvider`` backed by Superfill. One short-lived HTTP client per request; nothing to close."""

    def __init__(
        self,
        *,
        base_url: str,
        service_token: SecretStr,
        timeout_s: float = TIMEOUT_S,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not base_url.startswith(("https://", "http://")):
            raise ConfigError("superfill_url_invalid", "CF_SUPERFILL_URL must be an http(s) URL.")
        if not service_token.get_secret_value():
            raise ConfigError("github_not_configured", "CF_INTERNAL_SERVICE_TOKEN is empty.")
        self._url = base_url.rstrip("/") + TOKEN_PATH
        self._service_token = service_token
        self._timeout_s = timeout_s
        self._transport = transport

    @classmethod
    def from_settings(cls, settings: Settings) -> SuperfillBroker:
        if not settings.superfill_url or settings.internal_service_token is None:
            raise ConfigError(
                "github_not_configured",
                "GitHub repositories need CF_SUPERFILL_URL and CF_INTERNAL_SERVICE_TOKEN (Superfill's broker).",
            )
        return cls(base_url=settings.superfill_url, service_token=settings.internal_service_token)

    async def repo_token(
        self, *, user_id: str, connection_id: str, repository: str, access: Literal["pull", "push"]
    ) -> GitToken:
        payload = {"userId": user_id, "connectionId": connection_id, "repository": repository, "access": access}
        headers = {
            "Authorization": f"Bearer {self._service_token.get_secret_value()}",
            "Accept": "application/json",
        }
        try:
            async with httpx.AsyncClient(timeout=self._timeout_s, transport=self._transport) as client:
                response = await client.post(self._url, json=payload, headers=headers)
        except httpx.HTTPError as error:
            log.warning("broker_unreachable", repository=repository, error=type(error).__name__)
            raise RepoError(
                "broker_unavailable", "Superfill's GitHub broker could not be reached. Try again.", retryable=True
            ) from None

        if response.status_code == 200:
            token = _parse_token(response)
            log.info("broker_token_issued", repository=repository, access=access, expires_at=token.expires_at)
            return token
        error = _map_error(response, repository)
        log.warning("broker_refused", repository=repository, status=response.status_code, code=error.code)
        raise error


def _body(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}  # pyright: ignore[reportUnknownVariableType]


def _parse_token(response: httpx.Response) -> GitToken:
    data = _body(response)
    token, expires = data.get("token"), data.get("expiresAt")
    if not isinstance(token, str) or not token or not isinstance(expires, str):
        raise RepoError("broker_unavailable", "Superfill's GitHub broker sent an unexpected answer.", retryable=True)
    try:
        expires_at = datetime.fromisoformat(expires)
    except ValueError:
        raise RepoError(
            "broker_unavailable", "Superfill's GitHub broker sent an unexpected answer.", retryable=True
        ) from None
    return GitToken(token=SecretStr(token), expires_at=expires_at)


def _map_error(response: httpx.Response, repository: str) -> RepoError:
    status = response.status_code
    code = str(_body(response).get("error") or "")
    if status >= 500 or status == 429:
        return RepoError(
            "broker_unavailable", "Superfill's GitHub broker is not available right now. Try again.", retryable=True
        )
    if status in (401, 404):
        # 401: our service token is wrong. 404: the route is disabled (Superfill has no INTERNAL_SERVICE_TOKEN).
        return RepoError("github_not_configured", "Code Factory is not allowed to ask Superfill for GitHub access.")
    if code == "repo_not_installed":
        return RepoError(
            "repo_not_installed", f"The GitHub App is not installed on {repository}. Install it, then try again."
        )
    if code in _CONNECTION_CODES:
        return RepoError("not_connected", "GitHub is not connected (or needs reconnecting) in Superfill.")
    if status == 409 and code == "not_configured":
        return RepoError("github_not_configured", "GitHub is not configured in Superfill.")
    if status == 403:
        return RepoError("repo_forbidden", f"You do not have access to {repository}.")
    if status == 409:
        return RepoError("not_connected", "GitHub is not connected (or needs reconnecting) in Superfill.")
    return RepoError("broker_rejected", f"Superfill's GitHub broker refused the request (HTTP {status}).")
