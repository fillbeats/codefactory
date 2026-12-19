"""GitHubApi.create_pull_request: success, the 422 "already exists" case, and error mapping (httpx MockTransport)."""

from __future__ import annotations

import json

import httpx
import pytest
from pydantic import SecretStr

from codefactory.core import RepoError
from codefactory.repo import GitHubApi

TOKEN = SecretStr("ghs_prtokenfortestsonly")
PR = {"number": 7, "html_url": "https://github.com/acme/web/pull/7"}


def api(handle: httpx.MockTransport) -> GitHubApi:
    return GitHubApi(base_url="https://api.github.test", transport=handle)


async def open_pr(a: GitHubApi, **kw: object) -> tuple[int, str]:
    args: dict[str, object] = {
        "repository": "acme/web",
        "head": "codefactory/dark-mode-0190abcd",
        "base": "main",
        "title": "Add dark mode",
        "body": "Made by Code Factory.",
    }
    args.update(kw)
    return await a.create_pull_request(TOKEN, **args)  # type: ignore[arg-type]


async def test_creates_a_pull_request() -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json=PR)

    assert await open_pr(api(httpx.MockTransport(handle)), draft=True) == (7, "https://github.com/acme/web/pull/7")
    (request,) = seen
    assert (request.method, request.url.path) == ("POST", "/repos/acme/web/pulls")
    assert request.headers["authorization"] == "Bearer ghs_prtokenfortestsonly"
    assert request.headers["x-github-api-version"] == "2022-11-28"
    assert json.loads(request.content) == {
        "title": "Add dark mode",
        "head": "codefactory/dark-mode-0190abcd",
        "base": "main",
        "body": "Made by Code Factory.",
        "draft": True,
    }


async def test_already_exists_returns_the_open_pull_request() -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "POST":
            return httpx.Response(
                422,
                json={
                    "message": "Validation Failed",
                    "errors": [
                        {
                            "resource": "PullRequest",
                            "code": "custom",
                            "message": "A pull request already exists for acme:codefactory/dark-mode-0190abcd.",
                        }
                    ],
                },
            )
        return httpx.Response(200, json=[PR])

    assert await open_pr(api(httpx.MockTransport(handle))) == (7, PR["html_url"])
    get = seen[1]
    assert get.method == "GET"
    assert get.url.params["head"] == "acme:codefactory/dark-mode-0190abcd"
    assert get.url.params["state"] == "open"
    assert get.url.params["base"] == "main"


async def test_already_exists_but_not_found() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(422, json={"message": "Validation Failed", "errors": ["already exists"]})
        return httpx.Response(200, json=[])

    with pytest.raises(RepoError) as caught:
        await open_pr(api(httpx.MockTransport(handle)))
    assert caught.value.code == "pr_failed"


@pytest.mark.parametrize(
    ("status", "headers", "body", "code", "retryable"),
    [
        (401, {}, {"message": "Bad credentials"}, "github_unauthorized", False),
        (403, {}, {"message": "Resource not accessible by integration"}, "repo_forbidden", False),
        (403, {"x-ratelimit-remaining": "0"}, {"message": "rate limit"}, "github_rate_limited", True),
        (404, {}, {"message": "Not Found"}, "repo_not_found", False),
        (422, {}, {"message": "Validation Failed", "errors": [{"message": "No commits between main and x"}]},
         "pr_rejected", False),
        (502, {}, {}, "github_unavailable", True),
    ],
)  # fmt: skip
async def test_error_mapping(status: int, headers: dict[str, str], body: object, code: str, retryable: bool) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, headers=headers, json=body)

    with pytest.raises(RepoError) as caught:
        await open_pr(api(httpx.MockTransport(handle)))
    assert (caught.value.code, caught.value.retryable) == (code, retryable)
    assert "ghs_prtoken" not in caught.value.message
    if code == "pr_rejected":
        assert "No commits between" in caught.value.message


async def test_transport_error_is_retryable() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(RepoError) as caught:
        await open_pr(api(httpx.MockTransport(handle)))
    assert (caught.value.code, caught.value.retryable) == ("github_unavailable", True)


async def test_unexpected_answer_and_validation() -> None:
    with pytest.raises(RepoError) as caught:
        await open_pr(api(httpx.MockTransport(lambda r: httpx.Response(201, json={"number": "7"}))))
    assert caught.value.code == "pr_failed"
    with pytest.raises(RepoError) as caught:
        await open_pr(api(httpx.MockTransport(lambda r: httpx.Response(201, json=PR))), head="../evil")
    assert caught.value.code == "bad_branch"
    with pytest.raises(RepoError):
        GitHubApi(base_url="http://api.github.com")
