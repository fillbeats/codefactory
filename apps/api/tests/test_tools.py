"""``POST /tools/{tool_name}``: signatures, every tool, card mapping, ownership and idempotency (memory store)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from codefactory.api.signing import sign
from codefactory.api.tools import ANSWER_REUSE_SECONDS, MAX_BODY_BYTES
from codefactory.contracts import (
    CheckResult,
    DeliveryResult,
    DiffStats,
    ErrorInfo,
    GitHubRepoSource,
    RunMetrics,
    RunResult,
    TaskStatus,
)
from codefactory.contracts.tools import SIGNATURE_HEADER, TIMESTAMP_HEADER, ToolSuccess
from codefactory.core.testing import FakeClock
from codefactory.store import MemoryTaskStore

from .conftest import WRONG_SECRET, Superfill

CREATE = {"repository": "acme/web", "task": "Add a dark mode toggle to the settings page"}


def delivery(**changes: Any) -> DeliveryResult:
    base = DeliveryResult(
        branch="codefactory/dark-mode-0123abcd",
        base_branch="main",
        base_sha="a" * 40,
        commit_sha="b" * 40,
        bundle_artifact="delivery.bundle",
    )
    return base.model_copy(update=changes)


def result(task_id: str, *, files: int = 3, checks_pass: bool = True) -> RunResult:
    return RunResult(
        task_id=task_id,
        status=TaskStatus.succeeded,
        agent_finished=True,
        summary="Added the toggle.",
        diff_stats=DiffStats(files_changed=files, insertions=10, deletions=2, files=["a.ts"] * files),
        checks=[CheckResult(command="npm test", exit_code=0 if checks_pass else 1, duration_s=1.0, output_tail="")],
        metrics=RunMetrics(
            duration_s=1, agent_duration_s=1, iterations=1, prompt_tokens=1, completion_tokens=1, cost_usd=0, model="m"
        ),
        error=None,
        artifacts_path="/tmp/a",  # noqa: S108
        delivery=delivery(),
    )


async def created(superfill: Superfill, **kw: Any) -> str:
    response = await superfill.ok("create_task", {**CREATE, **kw.pop("payload", {})}, **kw)
    task_id: str = response["data"]["task_id"]
    return task_id


# ------------------------------------------------------------------------------------------------- transport and auth


async def test_unsigned_stale_tampered_or_wrongly_signed_calls_get_401(superfill: Superfill) -> None:
    stale = await superfill.tool("get_task", {"task_id": "x"}, timestamp=superfill.now() - 301)
    wrong_secret = await superfill.tool("get_task", {"task_id": "x"}, secret=WRONG_SECRET)
    raw = json.dumps({"callId": "c", "user": {"id": "user-a"}, "connectionId": None, "chatId": "c", "input": {}})
    stamp = superfill.now()
    good = sign(superfill.secret, stamp, raw.encode())
    tampered = await superfill.client.post(
        "/tools/list_tasks",
        content=raw.replace("user-a", "user-b"),
        headers={TIMESTAMP_HEADER: str(stamp), SIGNATURE_HEADER: good},
    )
    unsigned = await superfill.client.post("/tools/list_tasks", content=raw)
    for response in (stale, wrong_secret, tampered, unsigned):
        assert response.status_code == 401
        assert response.json() == {"detail": "invalid signature"}


async def test_signature_at_the_edge_of_the_window_passes(superfill: Superfill) -> None:
    await superfill.ok("list_tasks", timestamp=superfill.now() - 300)


async def test_unknown_tool_is_404_after_the_signature_check(superfill: Superfill) -> None:
    assert (await superfill.tool("delete_everything")).status_code == 404
    assert (await superfill.tool("delete_everything", secret=WRONG_SECRET)).status_code == 401


async def test_invalid_input_and_envelope_are_tool_failures(superfill: Superfill) -> None:
    bad_repo = await superfill.fail("create_task", {"repository": "not a repo", "task": "x"})
    assert bad_repo["code"] == "invalid_input"
    assert "repository" in bad_repo["message"]
    extra = await superfill.fail("get_task", {"task_id": "t", "sneaky": 1})
    assert extra["code"] == "invalid_input"

    raw = b'{"user": {"id": "user-a"}}'
    stamp = superfill.now()
    response = await superfill.client.post(
        "/tools/get_task",
        content=raw,
        headers={TIMESTAMP_HEADER: str(stamp), SIGNATURE_HEADER: sign(superfill.secret, stamp, b"get_task." + raw)},
    )
    assert response.status_code == 200
    assert response.json() == {
        "ok": False,
        "code": "invalid_request",
        "message": "The request is not a valid tool call.",
    }


async def test_oversized_body_is_413(superfill: Superfill) -> None:
    raw = b"x" * (MAX_BODY_BYTES + 1)
    stamp = superfill.now()
    response = await superfill.client.post(
        "/tools/create_task",
        content=raw,
        headers={TIMESTAMP_HEADER: str(stamp), SIGNATURE_HEADER: sign(superfill.secret, stamp, b"get_task." + raw)},
    )
    assert response.status_code == 413


# ------------------------------------------------------------------------------------------------- create_task


async def test_create_task_stores_a_github_task_and_returns_a_queued_card(
    superfill: Superfill, store: MemoryTaskStore
) -> None:
    response = await superfill.ok(
        "create_task",
        {**CREATE, "base_branch": "develop", "deliver": "branch", "require_approval": False, "checks": ["npm test"]},
        call_id="call-create",
        chat_id="chat-9",
    )
    ToolSuccess.model_validate(response)
    task_id = response["data"]["task_id"]
    assert response["card"] == {
        "kind": "task",
        "title": "Add a dark mode toggle to the settings page",
        "status": "queued",
        "detail": "Waiting for a free worker.",
        "agent": "default",  # the coding agent (profile) it runs on, by its label
    }
    assert response["data"]["task_id"] == task_id
    assert "is queued" in response["summary"] and task_id not in response["summary"]  # shown on the card: plain words
    assert response["data"]["status"] == "queued"

    record = await store.get_task(task_id)
    assert record is not None
    assert record.owner == "user-a"
    assert record.status is TaskStatus.queued
    assert record.spec.prompt == CREATE["task"]
    assert record.spec.repo == GitHubRepoSource(
        repository="acme/web", base_branch="develop", user_id="user-a", connection_id="conn-1"
    )
    assert record.spec.delivery.mode == "branch"
    assert record.spec.delivery.require_approval is False
    assert record.spec.checks == ["npm test"]
    assert record.spec.profile == "default"
    assert await store.pending_jobs() == 1


async def test_create_task_defaults_to_a_pull_request_after_approval(
    superfill: Superfill, store: MemoryTaskStore
) -> None:
    record = await store.get_task(await created(superfill))
    assert record is not None
    assert record.spec.delivery.mode == "pull_request"
    assert record.spec.delivery.require_approval is True
    assert record.spec.repo.kind == "github" and record.spec.repo.base_branch is None


async def test_create_task_on_an_existing_branch_continues_and_pushes_there(
    superfill: Superfill, store: MemoryTaskStore
) -> None:
    """1.7.0: fixing a pull request: the work starts from its branch and the change is pushed back to it."""
    record = await store.get_task(await created(superfill, payload={"branch": "feature/login"}))
    assert record is not None
    repo = record.spec.repo
    assert repo.kind == "github" and repo.work_branch == "feature/login" and repo.base_branch is None
    assert record.spec.delivery.branch == "feature/login"
    assert record.spec.delivery.mode == "pull_request"


async def test_create_task_refuses_a_bad_branch_name(superfill: Superfill) -> None:
    response = await superfill.fail("create_task", {**CREATE, "branch": "../etc"})
    assert response["code"] == "invalid_input" and "branch" in response["message"]


async def test_create_task_title_is_the_first_line_cut_to_80_chars(
    superfill: Superfill, store: MemoryTaskStore
) -> None:
    text = "\n\n  " + "Refactor   the\tbilling module " * 10 + "\x1b[31m\nSecond line"
    record = await store.get_task(await created(superfill, payload={"task": text}))
    assert record is not None
    assert len(record.title) == 80
    assert record.title.startswith("Refactor the billing module Refactor")
    assert record.title.endswith("…")
    assert record.spec.prompt == text  # the prompt itself is the user's words, unchanged


async def test_create_task_needs_a_github_connection(superfill: Superfill, store: MemoryTaskStore) -> None:
    failure = await superfill.fail("create_task", CREATE, connection_id=None)
    assert failure["code"] == "github_not_connected"
    assert await store.pending_jobs() == 0


async def test_create_task_is_idempotent_on_call_id(superfill: Superfill, store: MemoryTaskStore) -> None:
    first = await superfill.ok("create_task", CREATE, call_id="call-1")
    again = await superfill.ok("create_task", {**CREATE, "task": "something else"}, call_id="call-1")
    other_user = await superfill.ok("create_task", CREATE, call_id="call-1", user="user-b")
    assert again["data"]["task_id"] == first["data"]["task_id"]
    assert other_user["data"]["task_id"] != first["data"]["task_id"]
    assert await store.pending_jobs() == 2


# ------------------------------------------------------------------------------------------------- Superfill's contract


async def test_every_task_tool_returns_data_task_id_and_a_task_card(
    superfill: Superfill, store: MemoryTaskStore
) -> None:
    create = await superfill.ok("create_task", CREATE)
    task_id = create["data"]["task_id"]
    await store.update_task(task_id, status=TaskStatus.awaiting_approval, result=result(task_id))
    responses = {
        "create_task": create,
        "get_task": await superfill.ok("get_task", {"task_id": task_id}),
        "approve_task": await superfill.ok("approve_task", {"task_id": task_id}),
        "cancel_task": await superfill.ok("cancel_task", {"task_id": task_id}),
    }
    for name, response in responses.items():
        assert response["data"]["task_id"] == task_id, name
        assert response["card"]["kind"] == "task", name
        assert None not in response["card"].values(), name  # Superfill's card fields are optional, not nullable


async def test_get_task_with_a_new_call_id_every_refresh_sees_the_latest_status(
    superfill: Superfill, store: MemoryTaskStore
) -> None:
    task_id = await created(superfill, call_id="call-create")
    seen: list[str] = []
    for n, status in enumerate([TaskStatus.provisioning, TaskStatus.running_agent, TaskStatus.checking]):
        await store.update_task(task_id, status=status)
        response = await superfill.ok("get_task", {"task_id": task_id}, call_id=f"refresh-{n}")
        seen.append(response["data"]["status"])
    assert seen == ["provisioning", "running_agent", "checking"]
    # Even reusing an earlier call id never replays an old answer: only create_task deduplicates.
    await store.update_task(task_id, status=TaskStatus.failed, error=ErrorInfo(code="x", message="Broke."))
    again = await superfill.ok("get_task", {"task_id": task_id}, call_id="refresh-0")
    assert again["card"]["status"] == "failed"
    same_as_create = await superfill.ok("get_task", {"task_id": task_id}, call_id="call-create")
    assert same_as_create["data"]["status"] == "failed"


async def test_approve_cancel_and_list_never_deduplicate_by_call_id(
    superfill: Superfill, store: MemoryTaskStore
) -> None:
    task_id = await created(superfill, call_id="shared")
    listed = await superfill.ok("list_tasks", call_id="shared")
    assert [t["task_id"] for t in listed["data"]["tasks"]] == [task_id]
    early = await superfill.fail("approve_task", {"task_id": task_id}, call_id="shared")
    assert early["code"] == "not_ready"
    await store.update_task(task_id, status=TaskStatus.awaiting_approval, result=result(task_id))
    approved = await superfill.ok("approve_task", {"task_id": task_id}, call_id="shared")
    assert approved["data"]["status"] == "pushing"
    cancelled = await superfill.ok("cancel_task", {"task_id": task_id}, call_id="shared")
    assert cancelled["data"]["cancel_requested"] is True


# ------------------------------------------------------------------------------------------------- status mapping


@pytest.mark.parametrize(
    ("status", "card_status"),
    [
        (TaskStatus.queued, "queued"),
        (TaskStatus.provisioning, "running"),
        (TaskStatus.preparing_repo, "running"),
        (TaskStatus.running_agent, "running"),
        (TaskStatus.checking, "running"),
        (TaskStatus.awaiting_approval, "running"),
        (TaskStatus.pushing, "running"),
        (TaskStatus.succeeded, "succeeded"),
        (TaskStatus.failed, "failed"),
        (TaskStatus.cancelled, "failed"),
        (TaskStatus.timed_out, "failed"),
        (TaskStatus.budget_exceeded, "failed"),
    ],
)
async def test_status_maps_to_card_status(
    superfill: Superfill, store: MemoryTaskStore, status: TaskStatus, card_status: str
) -> None:
    task_id = await created(superfill)
    await store.update_task(task_id, status=status)
    response = await superfill.ok("get_task", {"task_id": task_id})
    assert response["card"]["status"] == card_status
    assert response["card"]["detail"]


async def test_awaiting_approval_card_says_what_is_ready(superfill: Superfill, store: MemoryTaskStore) -> None:
    task_id = await created(superfill)
    await store.update_task(task_id, status=TaskStatus.awaiting_approval, result=result(task_id, files=3))
    response = await superfill.ok("get_task", {"task_id": task_id})
    assert response["card"]["detail"] == (
        "Ready: 3 files changed, checks passed. Files: a.ts, a.ts, a.ts. "
        "Approving pushes the new branch and opens a pull request. "
        "Say 'approve' to push."
    )
    assert "approve_task" in response["summary"]

    await store.update_task(task_id, result=result(task_id, files=1, checks_pass=False))
    response = await superfill.ok("get_task", {"task_id": task_id})
    assert response["card"]["detail"] == (
        "Ready: 1 file changed, some checks failed. Files: a.ts. "
        "Approving pushes the new branch and opens a pull request. "
        "Say 'approve' to push."
    )


async def test_the_card_puts_files_that_run_on_push_first_and_says_so(
    superfill: Superfill, store: MemoryTaskStore
) -> None:
    """ "5 files changed, checks passed" hid a new workflow that runs with the repository's secrets."""
    task_id = await created(superfill)
    names = [*(f"src/{n}.ts" for n in range(5)), ".github/workflows/deploy\u202e.yml\n"]
    done = result(task_id)
    stats = DiffStats(files_changed=6, insertions=1, deletions=0, files=names)
    done = done.model_copy(update={"diff_stats": stats})
    await store.update_task(task_id, status=TaskStatus.awaiting_approval, result=done)
    response = await superfill.ok("get_task", {"task_id": task_id})
    detail = response["card"]["detail"]
    assert "Files: .github/workflows/deploy.yml, src/0.ts, src/1.ts, src/2.ts and 2 more." in detail
    assert "runs on GitHub with the repository's secrets" in detail and "\u202e" not in detail
    assert "tell the user" in response["summary"]


async def test_a_key_in_the_change_is_named_before_it_is_approved(superfill: Superfill, store: MemoryTaskStore) -> None:
    """The saved diff masks it, so nobody would have seen that a real key goes to GitHub."""
    task_id = await created(superfill)
    done = result(task_id)
    stats = DiffStats(files_changed=1, insertions=1, deletions=0, files=["a.ts"], keys=["a.ts:3", ".env"])
    done = done.model_copy(update={"diff_stats": stats})
    await store.update_task(task_id, status=TaskStatus.awaiting_approval, result=done)
    response = await superfill.ok("get_task", {"task_id": task_id})
    assert "⚠ Seems to contain a key or password: a.ts:3, .env." in response["card"]["detail"]
    assert response["card"]["detail"].endswith("Say 'approve' to push.")
    assert "Tell the user before they approve" in response["summary"]
    for keys in ([], ["a.ts:3"]):
        done = done.model_copy(update={"diff_stats": stats.model_copy(update={"keys": keys, "keys_unsearched": True})})
        await store.update_task(task_id, result=done)
        response = await superfill.ok("get_task", {"task_id": task_id})
        assert "Not all of it could be searched for keys and passwords." in response["card"]["detail"]


async def test_a_key_in_the_request_is_not_in_the_title(superfill: Superfill) -> None:
    """The title names the pull request; cut off at its length, a key in it would no longer look like one."""
    secret = "8f3a9b2c4d5e6f708192a3b4c5d6e7f8"  # noqa: S105 - made up
    task_id = await created(superfill, payload={"task": f"Use the mail service, our key is {secret}, and send mails"})
    response = await superfill.ok("get_task", {"task_id": task_id})
    assert "8f3a" not in response["card"]["title"] + response["summary"]


async def test_succeeded_card_links_the_pull_request(superfill: Superfill, store: MemoryTaskStore) -> None:
    task_id = await created(superfill)
    pr = delivery(pushed=True, pr_url="https://github.com/acme/web/pull/42", pr_number=42)
    await store.update_task(task_id, status=TaskStatus.succeeded, delivery=pr)
    response = await superfill.ok("get_task", {"task_id": task_id})
    assert response["card"]["url"] == "https://github.com/acme/web/pull/42"
    assert response["card"]["detail"] == "Pull request #42 opened from codefactory/dark-mode-0123abcd."
    assert "https://github.com/acme/web/pull/42" in response["summary"]
    assert "does not merge it" in response["summary"]  # the chat model must not report it as merged
    assert response["data"]["pr_number"] == 42


async def test_succeeded_branch_card_links_the_branch(superfill: Superfill, store: MemoryTaskStore) -> None:
    task_id = await created(superfill, payload={"deliver": "branch"})
    await store.update_task(task_id, status=TaskStatus.succeeded, delivery=delivery(pushed=True))
    response = await superfill.ok("get_task", {"task_id": task_id})
    assert response["card"]["url"] == "https://github.com/acme/web/tree/codefactory/dark-mode-0123abcd"


async def test_non_https_links_are_dropped(superfill: Superfill, store: MemoryTaskStore) -> None:
    task_id = await created(superfill)
    bad = delivery(pushed=True, pr_url="javascript:alert(1)", pr_number=1)
    await store.update_task(task_id, status=TaskStatus.succeeded, delivery=bad)
    response = await superfill.ok("get_task", {"task_id": task_id})
    assert "url" not in response["card"]
    assert response["data"]["url"] is None


async def test_failed_card_shows_the_error_message(superfill: Superfill, store: MemoryTaskStore) -> None:
    task_id = await created(superfill)
    error = ErrorInfo(code="checks_failed", message="npm test failed after the change.")
    await store.update_task(task_id, status=TaskStatus.failed, error=error)
    response = await superfill.ok("get_task", {"task_id": task_id})
    assert response["card"] == {
        "kind": "task",
        "title": "Add a dark mode toggle to the settings page",
        "status": "failed",
        "detail": "npm test failed after the change.",
        "agent": "default",  # the coding agent (profile) it runs on, by its label
    }
    assert response["data"]["error"] == {"code": "checks_failed", "message": "npm test failed after the change."}


# ------------------------------------------------------------------------------------------------- approve and cancel


async def test_approve_moves_to_pushing_and_is_safe_to_repeat(superfill: Superfill, store: MemoryTaskStore) -> None:
    task_id = await created(superfill)
    await store.update_task(task_id, status=TaskStatus.awaiting_approval, result=result(task_id))
    first = await superfill.ok("approve_task", {"task_id": task_id})
    assert first["card"]["status"] == "running"
    assert first["card"]["detail"] == "Approved. Pushing the branch and opening the pull request."
    again = await superfill.ok("approve_task", {"task_id": task_id})
    assert again["data"]["status"] == "pushing"
    assert await store.pending_jobs() == 2  # the run job (never claimed here) and one deliver job


async def test_approve_a_finished_task_fails(superfill: Superfill, store: MemoryTaskStore) -> None:
    task_id = await created(superfill)
    await store.update_task(task_id, status=TaskStatus.failed)
    failure = await superfill.fail("approve_task", {"task_id": task_id})
    assert failure["code"] == "task_finished"


async def test_cancel_a_queued_task(superfill: Superfill, store: MemoryTaskStore) -> None:
    task_id = await created(superfill)
    response = await superfill.ok("cancel_task", {"task_id": task_id})
    assert response["card"]["status"] == "failed"
    assert response["card"]["detail"] == "The task was cancelled."
    assert await store.pending_jobs() == 0
    again = await superfill.ok("cancel_task", {"task_id": task_id})
    assert again["data"]["status"] == "cancelled"


async def test_cancel_a_running_task_asks_the_worker(superfill: Superfill, store: MemoryTaskStore) -> None:
    task_id = await created(superfill)
    await store.update_task(task_id, status=TaskStatus.running_agent)
    response = await superfill.ok("cancel_task", {"task_id": task_id})
    assert response["card"] == {
        "kind": "task",
        "title": "Add a dark mode toggle to the settings page",
        "status": "running",
        "detail": "Cancelling…",
        "agent": "default",  # the coding agent (profile) it runs on, by its label
    }
    record = await store.get_task(task_id)
    assert record is not None and record.cancel_requested


async def test_cancel_a_succeeded_task_fails(superfill: Superfill, store: MemoryTaskStore) -> None:
    task_id = await created(superfill)
    await store.update_task(task_id, status=TaskStatus.succeeded)
    assert (await superfill.fail("cancel_task", {"task_id": task_id}))["code"] == "task_finished"


# ------------------------------------------------------------------------------------------------- ownership


async def test_other_users_tasks_are_invisible(superfill: Superfill, store: MemoryTaskStore) -> None:
    task_id = await created(superfill, user="user-a")
    await store.update_task(task_id, status=TaskStatus.awaiting_approval, result=result(task_id))
    for tool in ("get_task", "approve_task", "cancel_task"):
        failure = await superfill.fail(tool, {"task_id": task_id}, user="user-b")
        assert failure["code"] == "task_not_found"
        assert failure == await superfill.fail(tool, {"task_id": "no-such-task"}, user="user-b")
    listed = await superfill.ok("list_tasks", user="user-b")
    assert listed["data"]["tasks"] == []
    record = await store.get_task(task_id)
    assert record is not None
    assert record.status is TaskStatus.awaiting_approval and not record.cancel_requested


# ------------------------------------------------------------------------------------------------- list_tasks


async def test_list_tasks_newest_first_with_filter_and_limit(
    superfill: Superfill, store: MemoryTaskStore, clock: FakeClock
) -> None:
    ids: list[str] = []
    for n, repo in enumerate(["acme/web", "acme/api", "acme/web"]):
        ids.append(await created(superfill, payload={"repository": repo, "task": f"Task number {n}"}))
        clock.advance(1)
    pr = delivery(pushed=True, pr_url="https://github.com/acme/web/pull/3", pr_number=3)
    await store.update_task(ids[2], status=TaskStatus.succeeded, delivery=pr)

    everything = await superfill.ok("list_tasks")
    card = everything["card"]
    assert card["kind"] == "list" and card["title"] == "Code Factory tasks"
    assert [item["title"] for item in card["items"]] == ["Task number 2", "Task number 1", "Task number 0"]
    assert card["items"][0] == {
        "title": "Task number 2",
        "subtitle": "acme/web · Done",
        "url": "https://github.com/acme/web/pull/3",
        "badge": "succeeded",
    }
    assert "url" not in card["items"][1]
    assert ids[2] in everything["summary"]

    web = await superfill.ok("list_tasks", {"repository": "acme/web", "limit": 1})
    assert [t["task_id"] for t in web["data"]["tasks"]] == [ids[2]]
    assert web["card"]["title"] == "Code Factory tasks on acme/web"


async def test_list_tasks_caps_at_twenty(superfill: Superfill) -> None:
    for n in range(21):
        await created(superfill, payload={"task": f"Task {n}"})
    assert (await superfill.fail("list_tasks", {"limit": 21}))["code"] == "invalid_input"
    response = await superfill.ok("list_tasks", {"limit": 20})
    assert len(response["card"]["items"]) == 20


async def test_list_tasks_empty(superfill: Superfill) -> None:
    response = await superfill.ok("list_tasks")
    assert response["card"]["items"] == []
    assert response["summary"] == "The user has no Code Factory tasks."


async def test_cards_are_plain_printable_text(superfill: Superfill, store: MemoryTaskStore) -> None:
    task_id = await created(superfill)
    hostile = ErrorInfo(code="x", message="bad \x1b]52;c;ZXZpbA==\x07 thing\u202e" + "y" * 2000)
    await store.update_task(task_id, status=TaskStatus.failed, error=hostile)
    response = await superfill.ok("get_task", {"task_id": task_id})
    detail = response["card"]["detail"]
    assert "\x1b" not in detail and "\x07" not in detail and "\u202e" not in detail
    assert len(detail) <= 1000 and detail.endswith("…")
    assert datetime.fromisoformat(response["data"]["created_at"]) == datetime(2026, 1, 1, tzinfo=UTC)


# --- explain_code (contracts 1.4.0): read-only questions about a repository ----------------------------------------


async def test_explain_code_queues_a_read_only_question(superfill: Superfill, store: MemoryTaskStore) -> None:
    response = await superfill.ok("explain_code", {"repository": "acme/web"})
    record = await store.get_task(response["data"]["task_id"])
    assert record is not None
    assert record.spec.expect == "answer" and record.spec.delivery.mode == "none" and record.spec.checks == []
    assert "Summarize this repository" in record.spec.prompt
    assert response["card"]["kind"] == "task" and response["card"]["status"] == "queued"
    assert response["data"]["kind"] == "question"


async def test_a_finished_question_shows_its_answer_as_a_text_card(
    superfill: Superfill, store: MemoryTaskStore
) -> None:
    response = await superfill.ok("explain_code", {"repository": "acme/web", "question": "How does login work?"})
    task_id = response["data"]["task_id"]
    answer = "## Overview\nLogin lives in `src/auth.ts` and uses sessions.\x1b[31m"
    done = result(task_id).model_copy(update={"summary": answer, "delivery": None, "diff_stats": None, "checks": []})
    await store.update_task(task_id, status=TaskStatus.succeeded, result=done)
    got = await superfill.ok("get_task", {"task_id": task_id})
    assert got["card"]["kind"] == "text"
    assert got["card"]["body"].startswith("## Overview") and "\x1b" not in got["card"]["body"]
    assert got["data"]["answer"].startswith("## Overview")
    assert "data.answer" in got["summary"] and "own words" in got["summary"]  # the chat model answers from it


async def test_explain_code_needs_a_github_connection(superfill: Superfill) -> None:
    failure = await superfill.fail("explain_code", {"repository": "acme/web"}, connection_id=None)
    assert failure["code"] == "github_not_connected"


# --- a repeated question reuses the task (chat models repeat calls; each task is a full agent run) -----------------


def answered(task_id: str, text: str = "## Overview") -> RunResult:
    return result(task_id).model_copy(update={"summary": text, "delivery": None, "diff_stats": None, "checks": []})


async def test_the_same_question_while_it_runs_returns_the_same_task(
    superfill: Superfill, store: MemoryTaskStore
) -> None:
    first = await superfill.ok("explain_code", {"repository": "acme/web", "question": "How does login work?"})
    again = await superfill.ok("explain_code", {"repository": "acme/web", "question": "  how does LOGIN work? "})
    assert again["data"]["task_id"] == first["data"]["task_id"]
    assert len(await store.list_tasks(owner="user-a", limit=20)) == 1


async def test_a_question_answered_recently_returns_the_answer(
    superfill: Superfill, store: MemoryTaskStore, clock: FakeClock
) -> None:
    first = await superfill.ok("explain_code", {"repository": "acme/web"})
    task_id = first["data"]["task_id"]
    await store.update_task(task_id, status=TaskStatus.succeeded, result=answered(task_id))
    clock.advance(60)
    again = await superfill.ok("explain_code", {"repository": "acme/web"})
    assert again["data"]["task_id"] == task_id and again["card"]["kind"] == "text"


async def test_an_old_answer_or_a_failed_question_is_asked_again(
    superfill: Superfill, store: MemoryTaskStore, clock: FakeClock
) -> None:
    first = await superfill.ok("explain_code", {"repository": "acme/web"})
    task_id = first["data"]["task_id"]
    await store.update_task(task_id, status=TaskStatus.succeeded, result=answered(task_id))
    clock.advance(ANSWER_REUSE_SECONDS + 1)
    second = await superfill.ok("explain_code", {"repository": "acme/web"})
    assert second["data"]["task_id"] != task_id
    await store.update_task(
        second["data"]["task_id"], status=TaskStatus.failed, error=ErrorInfo(code="no_answer", message="none")
    )
    third = await superfill.ok("explain_code", {"repository": "acme/web"})
    assert third["data"]["task_id"] not in (task_id, second["data"]["task_id"])


async def test_a_different_question_branch_repository_or_user_is_a_new_task(superfill: Superfill) -> None:
    first = await superfill.ok("explain_code", {"repository": "acme/web", "question": "How does login work?"})
    ids = {first["data"]["task_id"]}
    for payload, kw in [
        ({"repository": "acme/web", "question": "How are tests run?"}, {}),
        ({"repository": "acme/web", "question": "How does login work?", "base_branch": "dev"}, {}),
        ({"repository": "acme/api", "question": "How does login work?"}, {}),
        ({"repository": "acme/web", "question": "How does login work?"}, {"user": "user-b"}),
    ]:
        response = await superfill.ok("explain_code", payload, **kw)
        ids.add(response["data"]["task_id"])
    assert len(ids) == 5


async def test_a_failed_task_summary_tells_the_model_not_to_retry_on_its_own(
    superfill: Superfill, store: MemoryTaskStore
) -> None:
    first = await superfill.ok("explain_code", {"repository": "acme/web"})
    task_id = first["data"]["task_id"]
    await store.update_task(task_id, status=TaskStatus.failed, error=ErrorInfo(code="no_answer", message="none"))
    got = await superfill.ok("get_task", {"task_id": task_id})
    assert "do not start it again unless they ask" in got["summary"]


# --- get_task with after_seq (contracts 1.5.0): the steps Superfill shows while it follows a running task -----------


async def test_get_task_after_seq_returns_new_steps_only(superfill: Superfill, store: MemoryTaskStore) -> None:
    from codefactory.contracts import TaskEvent, TaskEventKind

    task_id = await created(superfill)
    at = datetime(2026, 1, 1, tzinfo=UTC)
    events = [
        TaskEvent(task_id=task_id, seq=1, at=at, kind=TaskEventKind.status, summary="Starting a sandbox"),
        TaskEvent(task_id=task_id, seq=2, at=at, kind=TaskEventKind.command, summary="git ls-files | head"),
        TaskEvent(task_id=task_id, seq=3, at=at, kind=TaskEventKind.command_output, summary="exit 0 · README.md"),
        TaskEvent(
            task_id=task_id, seq=4, at=at, kind=TaskEventKind.other, summary="viewed /workspace/project/README.md"
        ),
        TaskEvent(task_id=task_id, seq=5, at=at, kind=TaskEventKind.agent_message, summary="x" * 1000),
    ]
    await store.append_events(task_id, events)
    first = await superfill.ok("get_task", {"task_id": task_id, "after_seq": 0})
    steps = first["data"]["steps"]
    assert [s["seq"] for s in steps] == [1, 2, 4, 5]  # command output is left out
    assert steps[1] == {"seq": 2, "kind": "command", "text": "git ls-files | head"}
    assert len(steps[3]["text"]) <= 240
    assert first["data"]["last_event_seq"] == 5
    again = await superfill.ok("get_task", {"task_id": task_id, "after_seq": 5})
    assert again["data"]["steps"] == [] and again["data"]["last_event_seq"] == 5
    plain = await superfill.ok("get_task", {"task_id": task_id})
    assert "steps" not in plain["data"]  # the model's own calls stay small


async def test_get_task_steps_are_capped_to_the_newest(superfill: Superfill, store: MemoryTaskStore) -> None:
    from codefactory.contracts import TaskEvent, TaskEventKind

    task_id = await created(superfill)
    at = datetime(2026, 1, 1, tzinfo=UTC)
    await store.append_events(
        task_id,
        [
            TaskEvent(task_id=task_id, seq=n, at=at, kind=TaskEventKind.command, summary=f"echo {n}")
            for n in range(1, 81)
        ],
    )
    got = await superfill.ok("get_task", {"task_id": task_id, "after_seq": 0})
    assert [s["seq"] for s in got["data"]["steps"]] == list(range(51, 81))
    assert got["data"]["last_event_seq"] == 80
    failure = await superfill.fail("get_task", {"task_id": task_id, "after_seq": -1})
    assert failure["code"] == "invalid_input"


# --- resume_task (contracts 1.6.0): continue a coding task that stopped early from the work it saved ---------------


def stopped(task_id: str, *, files: int) -> RunResult:
    return result(task_id, files=files).model_copy(update={"status": TaskStatus.failed, "delivery": None})


async def stopped_task(superfill: Superfill, store: MemoryTaskStore, *, files: int = 9) -> str:
    task_id = await created(superfill)
    await store.update_task(
        task_id,
        status=TaskStatus.failed,
        result=stopped(task_id, files=files),
        error=ErrorInfo(code="model_quota_exceeded", message="The model's usage limit was reached."),
    )
    return task_id


async def test_a_failed_task_card_says_its_work_was_saved_and_how_to_continue(
    superfill: Superfill, store: MemoryTaskStore
) -> None:
    task_id = await stopped_task(superfill, store)
    got = await superfill.ok("get_task", {"task_id": task_id})
    assert "Work saved: 9 file(s)" in got["card"]["detail"]
    assert "resume_task" in got["summary"] and "do not use create_task" in got["summary"]
    assert got["data"]["resumable"] is True and got["data"]["saved_work"]["files"] == 9


async def test_resume_task_starts_a_new_attempt_from_the_saved_work(
    superfill: Superfill, store: MemoryTaskStore
) -> None:
    task_id = await stopped_task(superfill, store)
    resumed = await superfill.ok("resume_task", {"task_id": task_id}, connection_id="conn-2")
    new = await store.get_task(resumed["data"]["task_id"])
    old = await store.get_task(task_id)
    assert new is not None and old is not None and new.id != task_id
    assert new.spec.resume_from == task_id
    assert new.title.startswith("Resume: ")
    assert (
        new.spec.prompt == old.spec.prompt
        and new.spec.delivery == old.spec.delivery
        and new.spec.checks == old.spec.checks
    )
    assert new.spec.repo.connection_id == "conn-2", "the connection used now, not the old one"  # type: ignore[union-attr]
    assert resumed["data"]["resumed_from"] == task_id and resumed["card"]["status"] == "queued"
    # Asked again while it runs: the same attempt, not another one.
    again = await superfill.ok("resume_task", {"task_id": task_id})
    assert again["data"]["task_id"] == new.id


async def test_a_task_that_saved_nothing_is_retried_from_scratch(superfill: Superfill, store: MemoryTaskStore) -> None:
    task_id = await stopped_task(superfill, store, files=0)
    resumed = await superfill.ok("resume_task", {"task_id": task_id})
    new = await store.get_task(resumed["data"]["task_id"])
    assert new is not None and new.spec.resume_from is None and new.title.startswith("Retry: ")


async def test_resume_task_refuses_what_cannot_be_resumed(superfill: Superfill, store: MemoryTaskStore) -> None:
    running = await created(superfill)
    assert (await superfill.fail("resume_task", {"task_id": running}))["code"] == "still_running"
    done = await created(superfill)
    await store.update_task(done, status=TaskStatus.succeeded, result=result(done))
    assert (await superfill.fail("resume_task", {"task_id": done}))["code"] == "already_succeeded"
    question = (await superfill.ok("explain_code", {"repository": "acme/web"}))["data"]["task_id"]
    await store.update_task(question, status=TaskStatus.failed, error=ErrorInfo(code="no_answer", message="none"))
    assert (await superfill.fail("resume_task", {"task_id": question}))["code"] == "not_resumable"
    stopped_id = await stopped_task(superfill, store)
    assert (await superfill.fail("resume_task", {"task_id": stopped_id}, user="user-b"))["code"] == "task_not_found"
    assert (await superfill.fail("resume_task", {"task_id": stopped_id}, connection_id=None))[
        "code"
    ] == "github_not_connected"


# --- needs_input: the agent asked the user for a fact only they have (harness eval R1) -----------------------------


async def test_a_task_that_asks_the_user_shows_the_question_and_is_not_resumed(
    superfill: Superfill, store: MemoryTaskStore
) -> None:
    task_id = await created(superfill)
    question = "Which brand colours should I use? Only the current blue (#0a84ff) is defined."
    await store.update_task(task_id, status=TaskStatus.failed, error=ErrorInfo(code="needs_input", message=question))
    got = await superfill.ok("get_task", {"task_id": task_id})
    assert got["card"]["detail"].startswith(f"Needs your answer: {question}")
    assert "Ask the user this question" in got["summary"] and "create_task" in got["summary"]
    assert "do not call resume_task" in got["summary"]
    assert "resumable" not in got["data"]
    assert got["data"]["needs_input"] == question
    refused = await superfill.fail("resume_task", {"task_id": task_id})
    assert refused["code"] == "needs_input"


async def test_a_task_can_run_its_checks_and_push_nothing(superfill: Superfill, store: MemoryTaskStore) -> None:
    response = await superfill.ok("create_task", {**CREATE, "deliver": "nothing", "checks": ["true"]})
    record = await store.get_task(response["data"]["task_id"])
    assert record is not None and record.spec.delivery.mode == "none" and record.spec.checks == ["true"]
    assert "public_note" not in record.spec.delivery.model_dump()  # an older machine would refuse the field


async def test_a_public_note_is_kept_for_delivery(superfill: Superfill, store: MemoryTaskStore) -> None:
    response = await superfill.ok("create_task", {**CREATE, "public_note": "Security hardening"})
    record = await store.get_task(response["data"]["task_id"])
    assert record is not None and record.spec.delivery.public_note == "Security hardening"
