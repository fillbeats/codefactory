"""The ``TaskStore`` contract (``codefactory.store.base``), run against every store: memory always, Postgres under
``-m docker`` (see ``conftest.py``). A store that passes this file behaves the way the API and worker expect."""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta

import pytest

from codefactory.contracts import (
    CheckResult,
    Delivery,
    DeliveryResult,
    ErrorInfo,
    GitHubRepoSource,
    LiveApp,
    LiveState,
    LocalApp,
    LocalRepoSource,
    RunMetrics,
    RunResult,
    TaskEvent,
    TaskEventKind,
    TaskSpec,
    TaskStatus,
)
from codefactory.contracts.machines import Machine, fingerprint
from codefactory.core import new_id
from codefactory.core.testing import FakeClock
from codefactory.store import LiveLink, TaskCounts, TaskStore


def gh_spec(repository: str = "acme/web", *, user: str = "user-a") -> TaskSpec:
    return TaskSpec(
        id=new_id(),
        prompt="Add a dark mode toggle",
        repo=GitHubRepoSource(repository=repository, user_id=user, connection_id="conn-1"),
        delivery=Delivery(mode="pull_request"),
        checks=["npm test"],
    )


def local_spec() -> TaskSpec:
    return TaskSpec(id=new_id(), prompt="Fix the bug", repo=LocalRepoSource(path="/tmp/repo"))  # noqa: S108


def event(task_id: str, seq: int, summary: str = "step", **data: object) -> TaskEvent:
    return TaskEvent(
        task_id=task_id,
        seq=seq,
        at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=seq),
        kind=TaskEventKind.status,
        summary=summary,
        data=dict(data),
    )


def run_result(task_id: str, status: TaskStatus = TaskStatus.succeeded) -> RunResult:
    return RunResult(
        task_id=task_id,
        status=status,
        agent_finished=True,
        summary="Added the toggle.",
        diff_stats=None,
        checks=[],
        metrics=RunMetrics(
            duration_s=12.5,
            agent_duration_s=10.0,
            iterations=7,
            prompt_tokens=1000,
            completion_tokens=200,
            cost_usd=0.04,
            model="test-model",
        ),
        error=None if status is TaskStatus.succeeded else ErrorInfo(code="checks_failed", message="Checks failed."),
        artifacts_path="/tmp/artifacts",  # noqa: S108
        delivery=DeliveryResult(
            branch="codefactory/dark-mode-0123abcd",
            base_branch="main",
            base_sha="a" * 40,
            commit_sha="b" * 40,
            bundle_artifact="delivery.bundle",
        ),
    )


async def create(store: TaskStore, spec: TaskSpec | None = None, *, owner: str = "user-a", **kw: str) -> str:
    record = await store.create_task(spec or gh_spec(user=owner), owner=owner, title="Dark mode", **kw)
    return record.id


# ------------------------------------------------------------------------------------------------------------ tasks


async def test_create_stores_a_queued_task_and_enqueues_its_run_job(store: TaskStore, clock: FakeClock) -> None:
    spec = gh_spec()
    record = await store.create_task(spec, owner="user-a", title="Dark mode", chat_id="chat-1", call_id="call-1")

    assert record.id == spec.id
    assert record.status is TaskStatus.queued
    assert record.owner == "user-a"
    assert record.title == "Dark mode"
    assert record.spec == spec
    assert record.created_at == record.updated_at == clock.now()
    assert record.started_at is None and record.finished_at is None
    assert record.result is None and record.delivery is None and record.error is None
    assert record.cancel_requested is False and record.last_event_seq == 0
    assert await store.get_task(spec.id) == record
    assert await store.pending_jobs() == 1
    job = await store.claim_job(worker_id="w1", lease_s=30, per_user_running=1)
    assert job is not None
    assert (job.task_id, job.owner, job.kind, job.attempts) == (spec.id, "user-a", "run", 1)


async def test_create_is_idempotent_on_owner_and_call_id(store: TaskStore) -> None:
    first = await store.create_task(gh_spec(), owner="user-a", title="One", call_id="call-1")
    again = await store.create_task(gh_spec(), owner="user-a", title="Two", call_id="call-1")
    other_owner = await store.create_task(gh_spec(user="user-b"), owner="user-b", title="Three", call_id="call-1")
    no_call_1 = await store.create_task(gh_spec(), owner="user-a", title="Four")
    no_call_2 = await store.create_task(gh_spec(), owner="user-a", title="Five")

    assert again == first
    assert len({first.id, other_owner.id, no_call_1.id, no_call_2.id}) == 4
    assert await store.pending_jobs() == 4  # the retried call enqueued nothing


async def test_create_rejects_a_reused_task_id(store: TaskStore) -> None:
    spec = gh_spec()
    await store.create_task(spec, owner="user-a", title="One")
    with pytest.raises(ValueError, match="already exists"):
        await store.create_task(spec, owner="user-a", title="Again")
    assert await store.pending_jobs() == 1


async def test_get_unknown_task_is_none(store: TaskStore) -> None:
    assert await store.get_task("no-such-task") is None


async def test_list_tasks_newest_first_filtered_by_owner_and_repository(store: TaskStore, clock: FakeClock) -> None:
    a1 = await create(store, gh_spec("acme/web"))
    clock.advance(1)
    a2 = await create(store, gh_spec("acme/api"))
    clock.advance(1)
    a3 = await create(store, local_spec())
    clock.advance(1)
    await create(store, gh_spec("acme/web", user="user-b"), owner="user-b")

    assert [r.id for r in await store.list_tasks(owner="user-a")] == [a3, a2, a1]
    assert [r.id for r in await store.list_tasks(owner="user-a", repository="acme/web")] == [a1]
    assert [r.id for r in await store.list_tasks(owner="user-a", limit=2)] == [a3, a2]
    assert await store.list_tasks(owner="nobody") == []


async def test_list_tasks_breaks_time_ties_by_id(store: TaskStore) -> None:
    ids = [await create(store) for _ in range(3)]  # same clock time; UUIDv7 ids sort in creation order
    assert [r.id for r in await store.list_tasks(owner="user-a")] == list(reversed(ids))


async def test_update_task_sets_started_once_and_finished_on_terminal(store: TaskStore, clock: FakeClock) -> None:
    task_id = await create(store)
    clock.advance(5)
    started = await store.update_task(task_id, status=TaskStatus.provisioning)
    assert started.status is TaskStatus.provisioning
    assert started.started_at == clock.now() == started.updated_at
    assert started.finished_at is None

    clock.advance(5)
    running = await store.update_task(task_id, status=TaskStatus.running_agent)
    assert running.started_at == started.started_at
    assert running.updated_at == clock.now()

    clock.advance(5)
    result = run_result(task_id, TaskStatus.failed)
    failed = await store.update_task(
        task_id, status=TaskStatus.failed, result=result, error=ErrorInfo(code="checks_failed", message="No.")
    )
    assert failed.finished_at == clock.now()
    assert failed.result == result
    assert failed.error == ErrorInfo(code="checks_failed", message="No.")
    assert await store.get_task(task_id) == failed


async def test_update_task_changes_only_given_fields(store: TaskStore) -> None:
    task_id = await create(store)
    result = run_result(task_id)
    assert result.delivery is not None
    await store.update_task(task_id, status=TaskStatus.awaiting_approval, result=result, delivery=result.delivery)
    error = ErrorInfo(code="broker_unavailable", message="Try again.")
    with_error = await store.update_task(task_id, error=error)
    assert with_error.status is TaskStatus.awaiting_approval
    assert with_error.result == result
    assert with_error.delivery == result.delivery
    assert with_error.error == error

    cleared = await store.update_task(task_id, clear_error=True)
    assert cleared.error is None
    assert cleared.result == result

    pushed = result.delivery.model_copy(update={"pushed": True, "pr_url": "https://github.com/acme/web/pull/7"})
    updated = await store.update_task(task_id, delivery=pushed)
    assert updated.delivery == pushed


async def test_a_terminal_status_never_changes_again(store: TaskStore, clock: FakeClock) -> None:
    """A worker's late write must not revive a task the user cancelled (review finding 4)."""
    task_id = await create(store)
    cancelled = await store.request_cancel(task_id)  # queued: cancelled at once
    assert cancelled.status is TaskStatus.cancelled
    clock.advance(5)
    result = run_result(task_id, TaskStatus.failed)
    late = await store.update_task(task_id, status=TaskStatus.provisioning, result=result)
    assert late.status is TaskStatus.cancelled
    assert late.finished_at == cancelled.finished_at
    assert late.result == result, "non-status fields are still recorded"
    again = await store.update_task(task_id, status=TaskStatus.succeeded)
    assert again.status is TaskStatus.cancelled and again.finished_at == cancelled.finished_at


async def test_update_unknown_task_raises_key_error(store: TaskStore) -> None:
    with pytest.raises(KeyError):
        await store.update_task("no-such-task", status=TaskStatus.failed)


async def test_cancel_queued_task_cancels_at_once_and_drops_its_job(store: TaskStore, clock: FakeClock) -> None:
    task_id = await create(store)
    clock.advance(3)
    record = await store.request_cancel(task_id)
    assert record.status is TaskStatus.cancelled
    assert record.finished_at == clock.now()
    assert record.error is not None and record.error.code == "cancelled"
    assert await store.pending_jobs() == 0
    assert await store.claim_job(worker_id="w1", lease_s=30, per_user_running=5) is None


async def test_cancel_awaiting_approval_cancels_at_once(store: TaskStore) -> None:
    task_id = await create(store)
    await store.update_task(task_id, status=TaskStatus.awaiting_approval)
    assert (await store.request_cancel(task_id)).status is TaskStatus.cancelled


async def test_cancel_running_task_only_flags_it(store: TaskStore) -> None:
    task_id = await create(store)
    job = await store.claim_job(worker_id="w1", lease_s=30, per_user_running=1)
    assert job is not None
    await store.update_task(task_id, status=TaskStatus.running_agent)
    record = await store.request_cancel(task_id)
    assert record.status is TaskStatus.running_agent
    assert record.cancel_requested is True
    assert await store.renew_lease(job.id, worker_id="w1", lease_s=30)  # the worker's job is untouched
    assert (await store.request_cancel(task_id)).cancel_requested is True


async def test_cancel_terminal_task_changes_nothing(store: TaskStore) -> None:
    task_id = await create(store)
    done = await store.update_task(task_id, status=TaskStatus.succeeded)
    assert await store.request_cancel(task_id) == done


async def test_cancel_unknown_task_raises_key_error(store: TaskStore) -> None:
    with pytest.raises(KeyError):
        await store.request_cancel("no-such-task")


async def test_approve_moves_to_pushing_and_enqueues_deliver_once(store: TaskStore, clock: FakeClock) -> None:
    task_id = await create(store)
    run_job = await store.claim_job(worker_id="w1", lease_s=30, per_user_running=1)
    assert run_job is not None
    await store.update_task(task_id, status=TaskStatus.awaiting_approval)
    await store.complete_job(run_job.id, worker_id="w1")
    clock.advance(10)

    approved = await store.approve(task_id)
    assert approved.status is TaskStatus.pushing
    assert approved.updated_at == clock.now()
    again = await store.approve(task_id)
    assert again.status is TaskStatus.pushing
    assert await store.pending_jobs() == 1
    job = await store.claim_job(worker_id="w2", lease_s=30, per_user_running=1)
    assert job is not None and job.kind == "deliver" and job.task_id == task_id


async def test_approve_in_other_status_changes_nothing(store: TaskStore) -> None:
    task_id = await create(store)
    queued = await store.get_task(task_id)
    assert await store.approve(task_id) == queued
    assert await store.pending_jobs() == 1


async def test_approve_unknown_task_raises_key_error(store: TaskStore) -> None:
    with pytest.raises(KeyError):
        await store.approve("no-such-task")


# ------------------------------------------------------------------------------------------------------------ events


async def test_events_are_idempotent_ordered_and_track_last_seq(store: TaskStore) -> None:
    task_id = await create(store)
    await store.append_events(task_id, [event(task_id, 1, "one"), event(task_id, 2, "two", n=2, nested={"a": [1]})])
    await store.append_events(task_id, [event(task_id, 2, "two again"), event(task_id, 3, "three")])
    await store.append_events(task_id, [event(task_id, 1, "late duplicate")])

    events = await store.list_events(task_id)
    assert [(e.seq, e.summary) for e in events] == [(1, "one"), (2, "two"), (3, "three")]
    assert events[1].data == {"n": 2, "nested": {"a": [1]}}
    assert events[0] == event(task_id, 1, "one")
    record = await store.get_task(task_id)
    assert record is not None and record.last_event_seq == 3


async def test_list_events_after_seq_and_limit(store: TaskStore) -> None:
    task_id = await create(store)
    await store.append_events(task_id, [event(task_id, seq) for seq in range(1, 11)])
    assert [e.seq for e in await store.list_events(task_id, after_seq=7)] == [8, 9, 10]
    assert [e.seq for e in await store.list_events(task_id, after_seq=2, limit=3)] == [3, 4, 5]
    assert await store.list_events(task_id, after_seq=10) == []
    assert await store.list_events("other-task") == []


async def test_append_events_keeps_highest_seq_when_batches_arrive_out_of_order(store: TaskStore) -> None:
    task_id = await create(store)
    await store.append_events(task_id, [event(task_id, 5)])
    await store.append_events(task_id, [event(task_id, 2)])
    await store.append_events(task_id, [])
    record = await store.get_task(task_id)
    assert record is not None and record.last_event_seq == 5


async def test_append_events_rejects_unknown_task_and_foreign_events(store: TaskStore) -> None:
    task_id = await create(store)
    with pytest.raises(KeyError):
        await store.append_events("no-such-task", [event("no-such-task", 1)])
    with pytest.raises(ValueError, match="another task"):
        await store.append_events(task_id, [event("other-task", 1)])


# ------------------------------------------------------------------------------------------------------------ queue


async def test_claim_returns_none_when_empty(store: TaskStore) -> None:
    assert await store.claim_job(worker_id="w1", lease_s=30, per_user_running=1) is None


async def test_claim_is_oldest_first_and_leased(store: TaskStore, clock: FakeClock) -> None:
    first = await create(store, owner="user-a")
    clock.advance(1)
    second = await create(store, owner="user-b")
    job1 = await store.claim_job(worker_id="w1", lease_s=30, per_user_running=1)
    job2 = await store.claim_job(worker_id="w2", lease_s=60, per_user_running=1)
    assert job1 is not None and job2 is not None
    assert (job1.task_id, job2.task_id) == (first, second)
    assert job1.lease_until == clock.now() + timedelta(seconds=30)
    assert job2.lease_until == clock.now() + timedelta(seconds=60)
    assert await store.claim_job(worker_id="w3", lease_s=30, per_user_running=1) is None
    assert await store.pending_jobs() == 0


async def test_claim_skips_owners_at_their_running_limit(store: TaskStore, clock: FakeClock) -> None:
    a1 = await create(store, owner="user-a")
    clock.advance(1)
    a2 = await create(store, owner="user-a")
    clock.advance(1)
    b1 = await create(store, owner="user-b")

    job = await store.claim_job(worker_id="w1", lease_s=30, per_user_running=1)
    assert job is not None and job.task_id == a1
    # a1's job is held but its task is still queued: it already counts against user-a.
    job = await store.claim_job(worker_id="w1", lease_s=30, per_user_running=1)
    assert job is not None and job.task_id == b1
    assert await store.claim_job(worker_id="w1", lease_s=30, per_user_running=1) is None
    # With a higher limit user-a's second task may start.
    job = await store.claim_job(worker_id="w1", lease_s=30, per_user_running=2)
    assert job is not None and job.task_id == a2


async def test_running_status_counts_against_the_owner_after_the_job_is_done(store: TaskStore) -> None:
    first = await create(store, owner="user-a")
    await create(store, owner="user-a")
    job = await store.claim_job(worker_id="w1", lease_s=30, per_user_running=1)
    assert job is not None and job.task_id == first
    await store.update_task(first, status=TaskStatus.pushing)
    await store.complete_job(job.id, worker_id="w1")
    assert await store.claim_job(worker_id="w1", lease_s=30, per_user_running=1) is None
    await store.update_task(first, status=TaskStatus.succeeded)
    assert await store.claim_job(worker_id="w1", lease_s=30, per_user_running=1) is not None


async def test_deliver_jobs_ignore_the_running_limit(store: TaskStore) -> None:
    task_id = await create(store, owner="user-a")
    run_job = await store.claim_job(worker_id="w1", lease_s=30, per_user_running=1)
    assert run_job is not None
    await store.update_task(task_id, status=TaskStatus.awaiting_approval)
    await store.complete_job(run_job.id, worker_id="w1")
    await create(store, owner="user-a")  # a second running task for user-a
    second = await store.claim_job(worker_id="w1", lease_s=30, per_user_running=1)
    assert second is not None and second.kind == "run"

    await store.approve(task_id)  # task is now pushing, user-a is over the limit
    deliver = await store.claim_job(worker_id="w2", lease_s=30, per_user_running=1)
    assert deliver is not None and deliver.kind == "deliver" and deliver.task_id == task_id


async def test_renew_lease_only_for_the_holder_and_until_somebody_else_has_the_job(
    store: TaskStore, clock: FakeClock
) -> None:
    await create(store)
    job = await store.claim_job(worker_id="w1", lease_s=30, per_user_running=1)
    assert job is not None
    clock.advance(20)
    assert await store.renew_lease(job.id, worker_id="w1", lease_s=30)
    assert not await store.renew_lease(job.id, worker_id="w2", lease_s=30)
    clock.advance(29)
    assert await store.renew_lease(job.id, worker_id="w1", lease_s=30)  # renewed at t=20 until t=50, now until t=79
    clock.advance(31)
    assert await store.renew_lease(job.id, worker_id="w1", lease_s=30)  # the database was away; nobody took it
    assert await store.expired_jobs() == []
    assert not await store.requeue_job(job.id), "a job whose worker is back stays with it"
    clock.advance(31)
    assert await store.requeue_job(job.id)
    assert not await store.renew_lease(job.id, worker_id="w1", lease_s=30)  # lost
    assert not await store.renew_lease("no-such-job", worker_id="w1", lease_s=30)


async def test_complete_job_removes_it_only_for_its_holder(store: TaskStore) -> None:
    await create(store)
    job = await store.claim_job(worker_id="w1", lease_s=30, per_user_running=1)
    assert job is not None
    await store.complete_job(job.id, worker_id="w2")
    assert await store.renew_lease(job.id, worker_id="w1", lease_s=30)
    await store.complete_job(job.id, worker_id="w1")
    assert not await store.renew_lease(job.id, worker_id="w1", lease_s=30)
    assert await store.pending_jobs() == 0
    await store.complete_job(job.id, worker_id="w1")  # twice is fine


async def test_release_job_makes_it_claimable_after_the_delay(store: TaskStore, clock: FakeClock) -> None:
    await create(store)
    job = await store.claim_job(worker_id="w1", lease_s=30, per_user_running=1)
    assert job is not None
    await store.release_job(job.id, worker_id="w2", retry_in_s=0)  # not the holder: ignored
    assert await store.pending_jobs() == 0
    await store.release_job(job.id, worker_id="w1", retry_in_s=10)
    assert await store.pending_jobs() == 1
    assert not await store.renew_lease(job.id, worker_id="w1", lease_s=30)
    assert await store.claim_job(worker_id="w2", lease_s=30, per_user_running=1) is None
    clock.advance(10)
    again = await store.claim_job(worker_id="w2", lease_s=30, per_user_running=1)
    assert again is not None and again.id == job.id and again.attempts == 2


async def test_expired_jobs_requeue_and_drop(store: TaskStore, clock: FakeClock) -> None:
    first = await create(store, owner="user-a")
    second = await create(store, owner="user-b")
    job1 = await store.claim_job(worker_id="w1", lease_s=10, per_user_running=1)
    job2 = await store.claim_job(worker_id="w2", lease_s=20, per_user_running=1)
    assert job1 is not None and job2 is not None
    assert await store.expired_jobs() == []
    clock.advance(15)
    expired = await store.expired_jobs()
    assert [j.id for j in expired] == [job1.id]
    assert expired[0].task_id == first and expired[0].attempts == 1
    clock.advance(10)
    assert [j.id for j in await store.expired_jobs()] == [job1.id, job2.id]
    assert [j.id for j in await store.expired_jobs(limit=1)] == [job1.id]

    assert await store.requeue_job(job1.id, retry_in_s=5)
    assert not await store.requeue_job("no-such-job")
    await store.drop_job(job2.id)
    assert await store.expired_jobs() == []
    assert await store.pending_jobs() == 1
    assert await store.claim_job(worker_id="w3", lease_s=10, per_user_running=1) is None
    clock.advance(5)
    retried = await store.claim_job(worker_id="w3", lease_s=10, per_user_running=1)
    assert retried is not None and retried.id == job1.id and retried.attempts == 2
    assert await store.claim_job(worker_id="w3", lease_s=10, per_user_running=1) is None
    record = await store.get_task(second)
    assert record is not None and record.status is TaskStatus.queued  # dropping a job leaves the task alone


async def test_pending_jobs_counts_unclaimed_jobs(store: TaskStore) -> None:
    assert await store.pending_jobs() == 0
    for owner in ("user-a", "user-b", "user-c"):
        await create(store, owner=owner)
    assert await store.pending_jobs() == 3
    await store.claim_job(worker_id="w1", lease_s=30, per_user_running=1)
    assert await store.pending_jobs() == 2


# ------------------------------------------------------------------------------------------------------------ approvals


async def test_stale_approvals(store: TaskStore, clock: FakeClock) -> None:
    old = await create(store)
    await store.update_task(old, status=TaskStatus.awaiting_approval)
    clock.advance(3600)
    fresh = await create(store)
    await store.update_task(fresh, status=TaskStatus.awaiting_approval)
    running = await create(store)
    await store.update_task(running, status=TaskStatus.running_agent)

    cutoff = clock.now() - timedelta(seconds=60)
    assert [r.id for r in await store.stale_approvals(older_than=cutoff)] == [old]
    assert [r.id for r in await store.stale_approvals(older_than=clock.now() + timedelta(seconds=1))] == [old, fresh]
    assert [r.id for r in await store.stale_approvals(older_than=clock.now() + timedelta(seconds=1), limit=1)] == [old]


# ------------------------------------------------------------------------------------------------------------ secrets


async def test_secrets_round_trip_per_workspace(store: TaskStore) -> None:
    await store.put_secret(owner="user-a", repository="acme/web", name="NPM_TOKEN", ciphertext=b"\x00cipher-1")
    await store.put_secret(owner="user-a", repository="acme/web", name="API_URL", ciphertext=b"cipher-2")
    await store.put_secret(owner="user-a", repository="acme/api", name="NPM_TOKEN", ciphertext=b"cipher-3")
    await store.put_secret(owner="user-b", repository="acme/web", name="NPM_TOKEN", ciphertext=b"cipher-4")
    await store.put_secret(owner="user-a", repository="acme/web", name="NPM_TOKEN", ciphertext=b"cipher-5")

    assert await store.list_secret_names(owner="user-a", repository="acme/web") == ["API_URL", "NPM_TOKEN"]
    assert await store.get_secrets(owner="user-a", repository="acme/web") == {
        "API_URL": b"cipher-2",
        "NPM_TOKEN": b"cipher-5",
    }
    assert await store.get_secrets(owner="user-b", repository="acme/web") == {"NPM_TOKEN": b"cipher-4"}
    assert await store.delete_secret(owner="user-a", repository="acme/web", name="NPM_TOKEN")
    assert not await store.delete_secret(owner="user-a", repository="acme/web", name="NPM_TOKEN")
    assert await store.list_secret_names(owner="user-a", repository="acme/web") == ["API_URL"]
    assert await store.get_secrets(owner="nobody", repository="acme/web") == {}


# ------------------------------------------------------------------------------------------------------------ extras


async def test_count_tasks_by_status(store: TaskStore) -> None:
    assert isinstance(store, TaskCounts)
    assert await store.count_tasks_by_status() == {}
    first = await create(store)
    await create(store)
    await store.update_task(first, status=TaskStatus.failed)
    assert await store.count_tasks_by_status() == {TaskStatus.queued: 1, TaskStatus.failed: 1}


# ------------------------------------------------------------------ live apps (1.9.0)


def live_state(clock: FakeClock, token: str, **over: object) -> LiveState:
    now = clock.now()
    data: dict[str, object] = {
        "token": token,
        "app": LiveApp(port=5173, title="Portfolio", sandbox_id="sbx-1", upstream_url="http://127.0.0.1:55012"),
        "started_at": now,
        "expires_at": now + timedelta(minutes=30),
        "ends_at": now + timedelta(hours=3),
    }
    data.update(over)
    return LiveState.model_validate(data)


async def test_a_live_app_is_kept_found_by_its_token_and_listed_until_stopped(
    store: TaskStore, clock: FakeClock
) -> None:
    task_id = await create(store)
    other = await create(store)
    before = await store.get_task(task_id)
    assert before is not None and before.live is None
    assert await store.live_link("a" * 32) is None
    assert await store.list_live_tasks() == []

    clock.advance(5)
    live = live_state(clock, "a" * 32)
    saved = await store.set_live(task_id, live)
    assert saved.live == live
    assert saved.updated_at == before.updated_at  # being used is not a status change
    assert await store.live_link("a" * 32) == LiveLink(task_id=task_id, owner=before.owner, live=live)
    assert [t.id for t in await store.list_live_tasks()] == [task_id]

    used = await store.set_live(task_id, live.model_copy(update={"expires_at": live.expires_at + timedelta(minutes=5)}))
    assert used.live is not None and used.live.expires_at == live.expires_at + timedelta(minutes=5)

    await store.set_live(task_id, live.model_copy(update={"stopped_at": clock.now()}))
    assert await store.list_live_tasks() == []
    stopped = await store.live_link("a" * 32)
    assert stopped is not None and stopped.live.stopped_at == clock.now()
    assert (await store.get_task(other)).live is None  # type: ignore[union-attr]


async def test_a_used_live_app_moves_forward_never_back_and_never_when_stopped(
    store: TaskStore, clock: FakeClock
) -> None:
    task_id, other = await create(store), await create(store)
    live = live_state(clock, "a" * 32)
    before = await store.set_live(task_id, live)
    await store.set_live(other, live_state(clock, "b" * 32))
    later = live.expires_at + timedelta(minutes=5, microseconds=123)
    assert await store.keep_live("a" * 32, later) is True
    record = await store.get_task(task_id)
    assert record is not None and record.live == live.model_copy(update={"expires_at": later})
    assert record.updated_at == before.updated_at
    assert await store.keep_live("a" * 32, live.expires_at) is False, "not back"
    assert await store.keep_live("c" * 32, later) is False, "nobody has that token"
    assert record.live is not None
    await store.set_live(task_id, record.live.model_copy(update={"stopped_at": clock.now()}))
    assert await store.keep_live("a" * 32, later + timedelta(minutes=5)) is False, "the worker stopped it"
    link, untouched = await store.live_link("a" * 32), await store.live_link("b" * 32)
    assert link is not None and link.live.expires_at == later and link.live.stopped_at == clock.now()
    assert untouched is not None and untouched.live.expires_at == live.expires_at


async def test_set_live_on_an_unknown_task_raises(store: TaskStore, clock: FakeClock) -> None:
    with pytest.raises(KeyError):
        await store.set_live("no-such-task", live_state(clock, "b" * 32))


# ------------------------------------------------------------------ user settings (D-38)


async def test_user_settings_are_saved_per_owner_and_replaced_whole(store: TaskStore, clock: FakeClock) -> None:
    assert await store.get_user_settings("user-a") == ({}, None)
    first = await store.put_user_settings("user-a", {"max_budget_usd": 10, "default_checks": ["npm test"]})
    assert await store.get_user_settings("user-a") == ({"max_budget_usd": 10, "default_checks": ["npm test"]}, first)
    assert await store.get_user_settings("user-b") == ({}, None)
    clock.advance(5)
    second = await store.put_user_settings("user-a", {"live_enabled": False})
    assert second > first
    assert await store.get_user_settings("user-a") == ({"live_enabled": False}, second)
    values, _ = await store.get_user_settings("user-a")
    values["live_enabled"] = True  # the caller's copy, never the stored one
    assert (await store.get_user_settings("user-a"))[0] == {"live_enabled": False}


# ------------------------------------------------------------------------------------------------ machines (D-44)


def a_machine(owner: str = "user-a", *, key_byte: int = 1, name: str = "laptop", at: datetime | None = None) -> Machine:
    public_key = base64.urlsafe_b64encode(bytes([key_byte]) * 32).decode().rstrip("=")
    return Machine(
        id=new_id(),
        owner=owner,
        name=name,
        platform="darwin-arm64",
        public_key=public_key,
        fingerprint=fingerprint(public_key),
        created_at=at or datetime(2026, 1, 1, tzinfo=UTC),
    )


def machine_spec(machine_id: str | None, *, user: str = "user-a") -> TaskSpec:
    return gh_spec(user=user).model_copy(update={"runs_on": machine_id})


async def test_machines_are_created_listed_newest_first_and_owner_scoped(store: TaskStore) -> None:
    older = await store.create_machine(a_machine(key_byte=1, name="old", at=datetime(2026, 1, 1, tzinfo=UTC)))
    newer = await store.create_machine(a_machine(key_byte=2, name="new", at=datetime(2026, 1, 2, tzinfo=UTC)))
    await store.create_machine(a_machine("user-b", key_byte=3))
    assert [m.id for m in await store.list_machines(owner="user-a")] == [newer.id, older.id]
    assert await store.get_machine(older.id) == older
    assert await store.get_machine("nope") is None


async def test_a_public_key_registers_only_once(store: TaskStore) -> None:
    await store.create_machine(a_machine(key_byte=7))
    with pytest.raises(ValueError, match="already registered"):
        await store.create_machine(a_machine("user-b", key_byte=7))


async def test_touch_records_when_and_how_a_machine_connected(store: TaskStore, clock: FakeClock) -> None:
    machine = await store.create_machine(a_machine())
    await store.touch_machine(machine.id, platform="linux-x86_64 (docker)", mode="host", version="0.2.0", slots=2)
    touched = await store.get_machine(machine.id)
    assert touched is not None
    assert touched.last_seen_at == clock.now()
    assert (touched.platform, touched.mode, touched.version, touched.slots) == (
        "linux-x86_64 (docker)",
        "host",
        "0.2.0",
        2,
    )


async def test_links_to_apps_that_ended_on_a_machine_are_forgotten(store: TaskStore, clock: FakeClock) -> None:
    mine = await store.create_machine(a_machine(key_byte=1))
    other = await store.create_machine(a_machine(key_byte=2))
    app = LocalApp(
        port=5173,
        title="App",
        url="http://app-0123456789abcdef.localhost:55012/",
        ends_at=clock.now() + timedelta(hours=3),
    )
    made: dict[str, str] = {}
    for name, machine in (("ended", mine), ("runs", mine), ("others", other), ("without", mine), ("new", mine)):
        if name == "new":
            clock.advance(60)
        made[name] = await create(store, machine_spec(machine.id))
        done = run_result(made[name]).model_copy(update={"local_app": None if name == "without" else app})
        await store.update_task(made[name], status=TaskStatus.succeeded, result=done)
    unfinished = await create(store, machine_spec(mine.id))
    before = clock.now() - timedelta(seconds=30)
    assert await store.end_local_apps(mine.id, except_for=[made["runs"]], before=before) == 1

    async def link(name: str) -> bool:
        record = await store.get_task(made[name])
        assert record is not None and record.result is not None and record.result.summary == "Added the toggle."
        return record.result.local_app is not None

    assert [await link(name) for name in made] == [False, True, True, False, True]
    assert (await store.get_task(unfinished)) is not None
    assert await store.end_local_apps(mine.id, except_for=[made["runs"]], before=before) == 0
    clock.advance(60)
    assert await store.end_local_apps(mine.id, except_for=[], before=clock.now()) == 2
    assert await store.end_local_apps("nobody", except_for=[], before=clock.now()) == 0


async def test_cloud_workers_never_claim_a_machines_job_and_machines_only_their_own(store: TaskStore) -> None:
    mine = await store.create_machine(a_machine(key_byte=1))
    other = await store.create_machine(a_machine(key_byte=2))
    on_machine = await create(store, machine_spec(mine.id))
    record = await store.get_task(on_machine)
    assert record is not None and record.machine_id == mine.id
    assert await store.pending_jobs() == 0  # nothing waits for Code Factory's own workers
    assert await store.claim_job(worker_id="cloud", lease_s=30, per_user_running=5) is None
    assert await store.claim_job(worker_id="m2", lease_s=30, per_user_running=5, machine_id=other.id) is None
    job = await store.claim_job(worker_id="m1", lease_s=30, per_user_running=5, machine_id=mine.id)
    assert job is not None and job.task_id == on_machine


async def test_tasks_on_a_machine_do_not_count_against_the_cloud_limit(store: TaskStore) -> None:
    machine = await store.create_machine(a_machine())
    on_machine = await create(store, machine_spec(machine.id))
    await store.claim_job(worker_id="m1", lease_s=30, per_user_running=1, machine_id=machine.id)
    await store.update_task(on_machine, status=TaskStatus.running_agent)
    cloud = await create(store)
    job = await store.claim_job(worker_id="cloud", lease_s=30, per_user_running=1)
    assert job is not None and job.task_id == cloud


async def test_a_machine_takes_its_owners_queued_task(store: TaskStore) -> None:
    machine = await store.create_machine(a_machine())
    task_id = await create(store)
    taken = await store.take_task(task_id, owner="user-a", machine_id=machine.id)
    assert taken.machine_id == machine.id
    assert (await store.take_task(task_id, owner="user-a", machine_id=machine.id)).machine_id == machine.id
    assert await store.claim_job(worker_id="cloud", lease_s=30, per_user_running=5) is None
    job = await store.claim_job(worker_id="m", lease_s=30, per_user_running=5, machine_id=machine.id)
    assert job is not None and job.task_id == task_id


async def test_take_task_refuses_what_it_cannot_take(store: TaskStore) -> None:
    mine = await store.create_machine(a_machine(key_byte=1))
    other = await store.create_machine(a_machine(key_byte=2))
    started = await create(store)
    claimed = await store.claim_job(worker_id="cloud", lease_s=30, per_user_running=5)
    assert claimed is not None and claimed.task_id == started
    with pytest.raises(ValueError, match="already being started"):
        await store.take_task(started, owner="user-a", machine_id=mine.id)
    task_id = await create(store)
    with pytest.raises(KeyError):
        await store.take_task(task_id, owner="user-b", machine_id=mine.id)
    with pytest.raises(KeyError):
        await store.take_task("missing", owner="user-a", machine_id=mine.id)
    meant_for_other = await create(store, machine_spec(other.id))
    with pytest.raises(ValueError, match="another of your machines"):
        await store.take_task(meant_for_other, owner="user-a", machine_id=mine.id)
    await store.request_cancel(task_id)
    with pytest.raises(ValueError, match="not waiting"):
        await store.take_task(task_id, owner="user-a", machine_id=mine.id)


async def test_revoking_a_machine_fails_its_waiting_tasks_and_hides_it(store: TaskStore) -> None:
    machine = await store.create_machine(a_machine())
    waiting = await create(store, machine_spec(machine.id))
    assert await store.revoke_machine(machine.id, owner="user-b") is None
    revoked = await store.revoke_machine(machine.id, owner="user-a")
    assert revoked is not None and revoked.revoked
    assert await store.list_machines(owner="user-a") == []
    record = await store.get_task(waiting)
    assert record is not None and record.status is TaskStatus.failed
    assert record.error is not None and record.error.code == "machine_revoked"
    assert await store.claim_job(worker_id="m", lease_s=30, per_user_running=5, machine_id=machine.id) is None
    again = await store.revoke_machine(machine.id, owner="user-a")
    assert again is not None and again.revoked_at == revoked.revoked_at


async def test_what_begins_to_wait_for_a_removed_machine_ends_too(store: TaskStore) -> None:
    """Given back by a run that was going on when the machine was removed: nobody would ever start it again."""
    machine = await store.create_machine(a_machine())
    other = await store.create_machine(a_machine(key_byte=2))
    running = await create(store, machine_spec(machine.id))
    job = await store.claim_job(worker_id="m", lease_s=30, per_user_running=5, machine_id=machine.id)
    assert job is not None
    cloud, elsewhere = await create(store), await create(store, machine_spec(other.id))
    await store.revoke_machine(machine.id, owner="user-a")
    assert await store.fail_jobs_of_removed_machines() == []  # it is still being run: the gateway ends it
    await store.release_job(job.id, worker_id="m")
    assert await store.fail_jobs_of_removed_machines() == [running]
    record = await store.get_task(running)
    assert record is not None and record.status is TaskStatus.failed and record.finished_at is not None
    assert record.error is not None and record.error.code == "machine_revoked"
    assert await store.fail_jobs_of_removed_machines() == []
    for task_id in (cloud, elsewhere):
        untouched = await store.get_task(task_id)
        assert untouched is not None and untouched.status is TaskStatus.queued


async def test_a_removed_machine_takes_no_task(store: TaskStore) -> None:
    machine = await store.create_machine(a_machine())
    task_id = await create(store)
    await store.revoke_machine(machine.id, owner="user-a")
    with pytest.raises(ValueError, match="was removed"):
        await store.take_task(task_id, owner="user-a", machine_id=machine.id)
    claimed = await store.claim_job(worker_id="cloud", lease_s=30, per_user_running=5)
    assert claimed is not None and claimed.task_id == task_id


async def test_events_can_be_listed_without_their_details(store: TaskStore) -> None:
    task_id = await create(store)
    await store.append_events(task_id, [event(task_id, n, f"step {n}", output="x" * 100) for n in (1, 2)])
    short = await store.list_events(task_id, with_data=False)
    assert [(e.seq, e.summary, e.data) for e in short] == [(1, "step 1", {}), (2, "step 2", {})]
    assert [e.data for e in await store.list_events(task_id)] == [{"output": "x" * 100}] * 2


async def test_a_deliver_job_of_a_machine_task_goes_to_cloud_workers(store: TaskStore) -> None:
    machine = await store.create_machine(a_machine())
    task_id = await create(store, machine_spec(machine.id))
    job = await store.claim_job(worker_id="m", lease_s=30, per_user_running=5, machine_id=machine.id)
    assert job is not None
    await store.update_task(task_id, status=TaskStatus.awaiting_approval, result=run_result(task_id))
    await store.complete_job(job.id, worker_id="m")
    await store.approve(task_id)
    deliver = await store.claim_job(worker_id="cloud", lease_s=30, per_user_running=1)
    assert deliver is not None and (deliver.task_id, deliver.kind) == (task_id, "deliver")


async def test_claim_can_be_limited_to_one_task(store: TaskStore) -> None:
    machine = await store.create_machine(a_machine())
    first = await create(store, machine_spec(machine.id))
    second = await create(store, machine_spec(machine.id))
    job = await store.claim_job(worker_id="m", lease_s=30, per_user_running=5, machine_id=machine.id, task_id=second)
    assert job is not None and job.task_id == second
    assert (
        await store.claim_job(worker_id="m", lease_s=30, per_user_running=5, machine_id=machine.id, task_id=second)
        is None
    )
    rest = await store.claim_job(worker_id="m", lease_s=30, per_user_running=5, machine_id=machine.id)
    assert rest is not None and rest.task_id == first


async def test_a_revocation_reaches_a_watcher_at_once(store: TaskStore) -> None:
    import asyncio

    machine = await store.create_machine(a_machine())
    seen: list[str] = []
    stop = asyncio.Event()
    watching = asyncio.create_task(store.watch_revocations(seen.append, stop))
    await asyncio.sleep(0.3)  # listening
    await store.revoke_machine(machine.id, owner="user-a")
    for _ in range(40):
        if seen:
            break
        await asyncio.sleep(0.05)
    stop.set()
    await asyncio.wait_for(watching, timeout=10)
    assert seen == [machine.id]


async def test_a_machines_orphaned_jobs_are_given_back(store: TaskStore) -> None:
    mine = await store.create_machine(a_machine(key_byte=1))
    other = await store.create_machine(a_machine(key_byte=2))
    task_id = await create(store, machine_spec(mine.id))
    others = await create(store, machine_spec(other.id))
    await store.claim_job(worker_id="gone", lease_s=600, per_user_running=5, machine_id=mine.id)
    await store.claim_job(worker_id="alive", lease_s=600, per_user_running=5, machine_id=other.id)
    await store.update_task(task_id, status=TaskStatus.running_agent)
    assert await store.release_machine_jobs(mine.id) == [task_id]
    record = await store.get_task(task_id)
    assert record is not None and record.status is TaskStatus.queued
    again = await store.claim_job(worker_id="new", lease_s=60, per_user_running=5, machine_id=mine.id)
    assert again is not None and (again.task_id, again.attempts) == (task_id, 2)
    assert await store.claim_job(worker_id="x", lease_s=60, per_user_running=5, machine_id=other.id) is None
    assert (await store.get_task(others)) is not None


async def test_a_planned_stop_does_not_count_as_a_start(store: TaskStore) -> None:
    task_id = await create(store)
    for _ in range(3):
        job = await store.claim_job(worker_id="w", lease_s=30, per_user_running=5)
        assert job is not None and (job.task_id, job.attempts) == (task_id, 1)
        await store.release_job(job.id, worker_id="w", counted=False)
    job = await store.claim_job(worker_id="w", lease_s=30, per_user_running=5)
    assert job is not None
    await store.release_job(job.id, worker_id="w")
    again = await store.claim_job(worker_id="w", lease_s=30, per_user_running=5)
    assert again is not None and again.attempts == 2


@pytest.mark.parametrize("status", [TaskStatus.awaiting_approval, TaskStatus.pushing, TaskStatus.succeeded])
async def test_recovery_never_runs_a_finished_task_again(store: TaskStore, status: TaskStatus) -> None:
    """The gateway can crash between storing a run's result and removing its job."""
    machine = await store.create_machine(a_machine())
    task_id = await create(store, machine_spec(machine.id))
    await store.claim_job(worker_id="gone", lease_s=600, per_user_running=5, machine_id=machine.id)
    await store.update_task(task_id, status=status)
    assert await store.release_machine_jobs(machine.id) == []
    record = await store.get_task(task_id)
    assert record is not None and record.status is status
    assert await store.claim_job(worker_id="new", lease_s=60, per_user_running=5, machine_id=machine.id) is None


async def test_text_and_numbers_a_database_cannot_hold_never_lose_the_work(store: TaskStore) -> None:
    """A check that prints a zero byte once lost a finished change: Postgres refused the whole result."""
    spec = gh_spec().model_copy(update={"prompt": "Fix \x00 this"})
    task = await store.create_task(spec, owner="user-a", title="Fix \x00 this")
    assert task.title == "Fix \ufffd this"
    odd = event(task.id, 1, "read \x00 bytes", out="\x7fELF\x00\x01", half="\ud800", n=float("nan"))
    await store.append_events(task.id, [odd])
    [stored] = await store.list_events(task.id)
    assert (stored.summary, stored.data) == (
        "read \ufffd bytes",
        {"out": "\x7fELF\ufffd\x01", "half": "\ufffd", "n": None},
    )
    result = run_result(task.id).model_copy(
        update={
            "summary": "Done\x00",
            "checks": [CheckResult(command="cat x", exit_code=0, duration_s=1, output_tail="\x00\x00")],
        }
    )
    await store.update_task(task.id, status=TaskStatus.succeeded, result=result)
    record = await store.get_task(task.id)
    assert record is not None and record.result is not None
    assert (record.spec.prompt, record.result.summary) == ("Fix \ufffd this", "Done\ufffd")
    assert record.result.checks[0].output_tail == "\ufffd\ufffd"
    assert [t.id for t in await store.list_tasks(owner="user-a")] == [task.id]


async def test_asking_for_what_cannot_exist_finds_nothing(store: TaskStore) -> None:
    task = await store.create_task(gh_spec(), owner="user-a", title="t")
    assert await store.get_task("\x00") is None
    assert await store.list_tasks(owner="user-a", repository="a\x00/b") == []
    assert await store.list_tasks(owner="\ud800") == []
    assert await store.list_events(task.id, after_seq=2**62) == []
    with pytest.raises(KeyError):
        await store.request_cancel("\x00")
