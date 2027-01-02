"""GitHubDeliverer's pull request logic (contracts 1.7.0): update an open pull request, open one, or neither.

The push itself is covered in packages/repo/tests/test_delivery.py; here it is replaced by a fake."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import httpx
import pytest
from pydantic import SecretStr

from codefactory.contracts import (
    CheckResult,
    Delivery,
    DeliveryResult,
    DiffStats,
    GitHubRepoSource,
    TaskEventKind,
    TaskRecord,
    TaskSpec,
    TaskStatus,
)
from codefactory.repo import GitToken
from codefactory.repo.delivery import PushOutcome
from codefactory.repo.github_api import GitHubApi
from codefactory.runner import LocalArtifactStore
from codefactory.worker import delivery as delivery_module
from codefactory.worker.delivery import GitHubDeliverer, quoted

from .fakes import NOW, run_result

TASK_ID = "01a2b3c4-0000-7000-8000-000000000001"
TOKEN = "ghs_deliverytokenfortestsonly0000000"  # noqa: S105 - test value


class Tokens:
    async def repo_token(
        self, *, user_id: str, connection_id: str, repository: str, access: Literal["pull", "push"]
    ) -> GitToken:
        return GitToken(token=SecretStr(TOKEN), expires_at=datetime.now(UTC) + timedelta(hours=1))


class FakeGitHub:
    """Answers the pull request calls; records every request."""

    def __init__(self, *, open_pr: int | None = None, default_branch: str = "main") -> None:
        self.open_pr = open_pr
        self.default = default_branch
        self.requests: list[tuple[str, str, dict[str, Any]]] = []

    def transport(self) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            body: dict[str, Any] = json.loads(request.content) if request.content else {}
            self.requests.append((request.method, request.url.path, {**body, **dict(request.url.params)}))
            path = request.url.path
            if request.method == "GET" and path.endswith("/pulls"):
                if self.open_pr is None:
                    return httpx.Response(200, json=[])
                url = f"https://github.com/acme/web/pull/{self.open_pr}"
                return httpx.Response(200, json=[{"number": self.open_pr, "html_url": url}])
            if request.method == "GET" and path == "/repos/acme/web":
                return httpx.Response(200, json={"default_branch": self.default})
            if request.method == "POST" and path.endswith("/pulls"):
                return httpx.Response(201, json={"number": 9, "html_url": "https://github.com/acme/web/pull/9"})
            if request.method == "POST" and path.endswith("/comments"):
                return httpx.Response(201, json={"id": 1})
            return httpx.Response(404, json={"message": "Not Found"})

        return httpx.MockTransport(handle)

    def calls(self, method: str, suffix: str) -> list[dict[str, Any]]:
        return [body for m, path, body in self.requests if m == method and path.endswith(suffix)]


def record(*, branch: str, updates_existing: bool, base_branch: str | None = None) -> TaskRecord:
    spec = TaskSpec(
        id=TASK_ID,
        prompt="Fix the failing login test",
        repo=GitHubRepoSource(
            repository="acme/web", base_branch=base_branch, work_branch=branch, user_id="u1", connection_id="c1"
        ),
        delivery=Delivery(mode="pull_request", branch=branch),
    )
    delivered = DeliveryResult(
        branch=branch,
        base_branch=branch if updates_existing else (base_branch or "main"),
        base_sha="a" * 40,
        commit_sha="b" * 40,
        bundle_artifact="delivery.bundle",
        updates_existing=updates_existing,
    )
    return TaskRecord(
        id=TASK_ID,
        owner="u1",
        title="Fix the failing login test",
        status=TaskStatus.pushing,
        spec=spec,
        created_at=NOW,
        updated_at=NOW,
        result=run_result(TASK_ID, TaskStatus.succeeded, delivery=delivered),
        delivery=delivered,
    )


async def deliver(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    github: FakeGitHub,
    task: TaskRecord,
    outcome: PushOutcome,
) -> tuple[DeliveryResult, list[str], dict[str, Any]]:
    artifacts = LocalArtifactStore(tmp_path / "artifacts")
    await artifacts.write_bytes(TASK_ID, "delivery.bundle", b"# v2 git bundle\n")
    pushed: dict[str, Any] = {}

    async def fake_push(bundle: Path, **kw: Any) -> PushOutcome:
        pushed.update(kw)
        return outcome

    monkeypatch.setattr(delivery_module, "push_bundle", fake_push)
    events: list[str] = []

    async def emit(kind: TaskEventKind, summary: str, data: Mapping[str, Any]) -> None:
        events.append(summary)

    deliverer = GitHubDeliverer(
        tokens=Tokens(),
        github=GitHubApi(base_url="https://api.github.test", transport=github.transport()),
        artifacts=artifacts,
    )
    result = await deliverer.deliver(task, emit=emit)
    return result, events, pushed


async def test_an_open_pull_request_is_updated_and_told_what_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = FakeGitHub(open_pr=12)
    task = record(branch="feature/login", updates_existing=True)
    outcome = PushOutcome(commit_sha="b" * 40, already_there=False, branch="feature/login")
    result, events, pushed = await deliver(tmp_path, monkeypatch, github, task, outcome)

    assert pushed["updates_existing"] is True and pushed["branch"] == "feature/login"
    assert (result.pr_number, result.pr_updated, result.pushed) == (12, True, True)
    assert result.pr_url == "https://github.com/acme/web/pull/12"
    assert github.calls("POST", "/pulls") == [], "no second pull request"
    comments = github.calls("POST", "/issues/12/comments")
    assert len(comments) == 1 and "Code Factory pushed bbbbbbbbbb" in comments[0]["body"]
    assert "Fix the failing login test" in comments[0]["body"]
    assert "Pull request #12 updated" in events


async def test_a_key_the_user_gave_is_not_told_on_github(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The pull request repeats the request and what the agent said about it: the key in them was public with it."""
    secret = "8f3a9b2c4d5e6f708192a3b4c5d6e7f8"  # noqa: S105 - made up
    for open_pr, updates in ((None, False), (12, True)):
        github = FakeGitHub(open_pr=open_pr)
        task = record(branch="codefactory/mail", updates_existing=updates)
        assert task.result is not None
        stats = DiffStats(files_changed=1, insertions=1, deletions=0, files=["a.ts"], keys=["src/`mail`.ts:3"])
        stats = stats.model_copy(update={"keys_unsearched": updates})
        command = f"MAIL_KEY={secret} npm test `x`"
        check = CheckResult(command=command, exit_code=0, duration_s=1, output_tail="", timed_out=False)
        task = task.model_copy(
            update={
                "title": f"Our key is {secret}",
                "spec": task.spec.model_copy(update={"prompt": f"Send mails.\nOur key is {secret}"}),
                "result": task.result.model_copy(
                    update={"summary": f"Set MAIL={secret} there", "diff_stats": stats, "checks": [check]}
                ),
            }
        )
        outcome = PushOutcome(commit_sha="b" * 40, already_there=False, branch="codefactory/mail")
        await deliver(tmp_path, monkeypatch, github, task, outcome)
        sent = [body for method, _, body in github.requests if method == "POST"]
        assert len(sent) == 1 and secret not in str(sent) and "[REDACTED]" in str(sent)
        assert "`src/mail.ts:3`" in str(sent), "also in the note on a pull request that is open already"
        assert ("could be searched" in str(sent)) is updates
        assert "`MAIL_KEY=[REDACTED] npm test 'x'`" in str(sent[0]["body"])


async def test_a_replayed_push_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    github = FakeGitHub(open_pr=12)
    task = record(branch="feature/login", updates_existing=True)
    outcome = PushOutcome(commit_sha="c" * 40, already_there=False, branch="feature/login", rebased_onto="d" * 40)
    result, events, _ = await deliver(tmp_path, monkeypatch, github, task, outcome)
    assert (result.commit_sha, result.rebased_onto) == ("c" * 40, "d" * 40)
    assert any("had new commits" in e for e in events)
    assert "added on top of dddddddddd" in github.calls("POST", "/issues/12/comments")[0]["body"]


async def test_an_existing_branch_without_a_pull_request_gets_one_into_the_default_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = FakeGitHub(open_pr=None, default_branch="trunk")
    task = record(branch="feature/login", updates_existing=True)
    outcome = PushOutcome(commit_sha="b" * 40, already_there=False, branch="feature/login")
    result, _, _ = await deliver(tmp_path, monkeypatch, github, task, outcome)
    created = github.calls("POST", "/pulls")
    assert len(created) == 1 and (created[0]["head"], created[0]["base"]) == ("feature/login", "trunk")
    assert (result.pr_number, result.pr_updated) == (9, False)


async def test_pushing_straight_to_the_default_branch_opens_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = FakeGitHub(open_pr=None, default_branch="main")
    task = record(branch="main", updates_existing=True)
    outcome = PushOutcome(commit_sha="b" * 40, already_there=False, branch="main")
    result, _, _ = await deliver(tmp_path, monkeypatch, github, task, outcome)
    assert github.calls("POST", "/pulls") == []
    assert (result.pushed, result.pr_number, result.branch) == (True, None, "main")


async def test_a_renamed_new_branch_opens_its_pull_request_from_the_new_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = FakeGitHub(open_pr=None)
    task = record(branch="codefactory/fix-login-01a2b3c4", updates_existing=False)
    outcome = PushOutcome(commit_sha="b" * 40, already_there=False, branch="codefactory/fix-login-01a2b3c4-2")
    result, events, _ = await deliver(tmp_path, monkeypatch, github, task, outcome)
    created = github.calls("POST", "/pulls")
    assert created[0]["head"] == "codefactory/fix-login-01a2b3c4-2" and created[0]["base"] == "main"
    assert result.branch == "codefactory/fix-login-01a2b3c4-2"
    assert any("was taken by other work" in e for e in events)


def test_the_agents_words_in_a_pull_request_are_a_quote_that_does_nothing() -> None:
    """The summary comes from a model that read the repository: it must not notify people or close issues."""
    text = "Done, @octocat and @acme/team.\n\n# Heading\nFixes #12, closes acme/web#3. See a@b.com, `@app.route`, #7."
    lines = quoted(text)
    body = "\n".join(lines)
    assert all(line.startswith("> ") for line in lines)
    assert "@octocat" not in body and "@acme" not in body and "octocat" in body
    assert "Fixes #12" not in body and "closes acme/web#3" not in body and "#7" in body
    assert "a@b.com" in body and "`@app.route`" in body


async def test_with_a_public_note_neither_the_prompt_nor_the_agents_words_are_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for open_pr, updates in ((None, False), (12, True)):
        github = FakeGitHub(open_pr=open_pr)
        task = record(branch="codefactory/hardening", updates_existing=updates)
        delivery = task.spec.delivery.model_copy(update={"public_note": "Security hardening"})
        secret_prompt = task.spec.model_copy(update={"prompt": "The admin route lets anyone in", "delivery": delivery})
        assert task.result is not None
        result = task.result.model_copy(update={"summary": "I closed the hole in /admin."})
        task = task.model_copy(update={"spec": secret_prompt, "result": result, "title": "The admin route"})
        outcome = PushOutcome(commit_sha="b" * 40, already_there=False, branch="codefactory/hardening")
        await deliver(tmp_path, monkeypatch, github, task, outcome)
        sent = github.calls("POST", "/issues/12/comments") if open_pr else github.calls("POST", "/pulls")
        assert "Security hardening" in sent[0]["body"]
        assert "admin" not in str(sent) and "hole" not in str(sent)
