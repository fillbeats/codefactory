"""``GitHubApi``: the few GitHub REST calls delivery needs (brief 02 §3 WS-G.3). httpx; tokens never logged."""

from __future__ import annotations

from typing import Any, cast

import httpx
from pydantic import SecretStr

from codefactory.core import RepoError, get_logger
from codefactory.core.text import parse_json
from codefactory.repo.gitutil import check_branch, check_repository

log = get_logger(__name__)

API_VERSION = "2022-11-28"
TIMEOUT_S = 30.0
MAX_BODY_CHARS = 60_000  # GitHub's limit is 65,536


class GitHubApi:
    """GitHub's REST API with a per-call installation token. One short-lived client per call; nothing to close."""

    def __init__(
        self,
        *,
        base_url: str = "https://api.github.com",
        timeout_s: float = TIMEOUT_S,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not base_url.startswith("https://"):
            raise RepoError("bad_github_api_url", "The GitHub API URL must use https.")
        self._base = base_url.rstrip("/")
        self._timeout_s = timeout_s
        self._transport = transport

    async def create_pull_request(
        self,
        token: SecretStr,
        repository: str,
        head: str,
        base: str,
        title: str,
        body: str,
        draft: bool = False,
    ) -> tuple[int, str]:
        """Open a pull request from ``head`` into ``base`` and return ``(number, html_url)``.

        If GitHub answers that one already exists for ``head`` (a retried delivery), returns that open pull request.
        """
        check_repository(repository)
        check_branch(head)
        check_branch(base)
        payload = {"title": title[:256], "head": head, "base": base, "body": body[:MAX_BODY_CHARS], "draft": draft}
        async with self._client(token) as client:
            response = await self._send(client, "POST", f"/repos/{repository}/pulls", json=payload)
            if response.status_code == 201:
                number, url = _pull(_json(response))
                log.info("pull_request_opened", repository=repository, number=number)
                return number, url
            if response.status_code == 422 and _already_exists(response):
                owner = repository.split("/", 1)[0]
                found = await self._send(
                    client,
                    "GET",
                    f"/repos/{repository}/pulls",
                    params={"head": f"{owner}:{head}", "base": base, "state": "open", "per_page": "1"},
                )
                items = _json(found) if found.status_code == 200 else None
                if isinstance(items, list) and items:
                    number, url = _pull(cast("list[object]", items)[0])
                    log.info("pull_request_exists", repository=repository, number=number)
                    return number, url
                raise RepoError("pr_failed", "GitHub says a pull request exists for the branch, but it was not found.")
            raise _error(response, repository)

    async def open_pull_request_for(self, token: SecretStr, repository: str, head: str) -> tuple[int, str] | None:
        """The open pull request whose head is ``head`` in ``repository`` itself, as ``(number, html_url)``; None
        when there is none (contracts 1.7.0: work continued on a pull request's branch updates that request)."""
        check_repository(repository)
        check_branch(head)
        owner = repository.split("/", 1)[0]
        async with self._client(token) as client:
            found = await self._send(
                client,
                "GET",
                f"/repos/{repository}/pulls",
                params={"head": f"{owner}:{head}", "state": "open", "per_page": "1"},
            )
        if found.status_code != 200:
            raise _error(found, repository)
        items = _json(found)
        if isinstance(items, list) and items:
            return _pull(cast("list[object]", items)[0])
        return None

    async def default_branch(self, token: SecretStr, repository: str) -> str:
        """The repository's default branch, e.g. ``main``."""
        check_repository(repository)
        async with self._client(token) as client:
            response = await self._send(client, "GET", f"/repos/{repository}")
        if response.status_code != 200:
            raise _error(response, repository)
        name = _as_dict(_json(response)).get("default_branch")
        if not isinstance(name, str) or not name:
            raise RepoError("github_unexpected", "GitHub did not say which branch is the default.")
        return check_branch(name)

    async def comment(self, token: SecretStr, repository: str, number: int, body: str) -> None:
        """Adds a comment to pull request (or issue) ``number``. Best effort for the caller: raises on failure."""
        check_repository(repository)
        async with self._client(token) as client:
            response = await self._send(
                client, "POST", f"/repos/{repository}/issues/{number}/comments", json={"body": body[:MAX_BODY_CHARS]}
            )
        if response.status_code != 201:
            raise _error(response, repository)

    def _client(self, token: SecretStr) -> httpx.AsyncClient:
        headers = {
            "Authorization": f"Bearer {token.get_secret_value()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": "codefactory",
        }
        return httpx.AsyncClient(
            base_url=self._base, headers=headers, timeout=self._timeout_s, transport=self._transport
        )

    @staticmethod
    async def _send(client: httpx.AsyncClient, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            return await client.request(method, path, **kwargs)
        except httpx.HTTPError as error:
            log.warning("github_unreachable", error=type(error).__name__)
            raise RepoError("github_unavailable", "GitHub could not be reached. Try again.", retryable=True) from None


def _as_dict(value: object) -> dict[str, object]:
    return cast("dict[str, object]", value) if isinstance(value, dict) else {}


def _json(response: httpx.Response) -> object:
    try:
        return cast(object, parse_json(response.content))
    except ValueError:
        return None


def _pull(data: object) -> tuple[int, str]:
    pull = _as_dict(data)
    number, url = pull.get("number"), pull.get("html_url")
    if type(number) is not int or not isinstance(url, str) or not url.startswith("https://"):
        raise RepoError("pr_failed", "GitHub sent an unexpected answer for the pull request.")
    return number, url


def _messages(response: httpx.Response) -> list[str]:
    data = _as_dict(_json(response))
    found = [str(data.get("message") or "")]
    errors = data.get("errors")
    if isinstance(errors, list):
        for item in cast("list[object]", errors):
            if isinstance(item, str):
                found.append(item)
            else:
                found.append(str(_as_dict(item).get("message") or ""))
    return [m for m in found if m]


def _already_exists(response: httpx.Response) -> bool:
    return any("already exists" in m.lower() for m in _messages(response))


def _error(response: httpx.Response, repository: str) -> RepoError:
    status = response.status_code
    detail = "; ".join(_messages(response))[:300]
    if status >= 500:
        return RepoError("github_unavailable", "GitHub is not available right now. Try again.", retryable=True)
    if status == 401:
        return RepoError("github_unauthorized", "GitHub did not accept Code Factory's token.")
    if status == 429 or (status == 403 and response.headers.get("x-ratelimit-remaining") == "0"):
        return RepoError("github_rate_limited", "GitHub's rate limit was reached. Try again later.", retryable=True)
    if status == 403:
        return RepoError("repo_forbidden", f"Code Factory may not open pull requests on {repository}.")
    if status == 404:
        return RepoError("repo_not_found", f"{repository} was not found on GitHub.")
    if status in (301, 302, 307, 308):
        return RepoError("repo_moved", f"{repository} was renamed or moved on GitHub. Choose it again in Superfill.")
    if status == 422:
        return RepoError("pr_rejected", f"GitHub refused the pull request: {detail or 'validation failed'}.")
    return RepoError("pr_failed", f"GitHub answered HTTP {status} to the pull request.")
