"""``/v1`` (signed reads, events, resumable SSE) and the ops endpoints."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import cast

import httpx
import pytest

from codefactory.api import create_app
from codefactory.contracts import (
    Delivery,
    GitHubRepoSource,
    TaskEvent,
    TaskEventKind,
    TaskSpec,
    TaskStatus,
)
from codefactory.core import ConfigError, Settings, new_id
from codefactory.store import MemoryTaskStore

from .conftest import WRONG_SECRET, Superfill


def spec(user: str = "user-a") -> TaskSpec:
    return TaskSpec(
        id=new_id(),
        prompt="Add dark mode",
        repo=GitHubRepoSource(repository="acme/web", user_id=user, connection_id="conn-1"),
        delivery=Delivery(mode="pull_request"),
    )


def event(task_id: str, seq: int) -> TaskEvent:
    return TaskEvent(
        task_id=task_id,
        seq=seq,
        at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=seq),
        kind=TaskEventKind.status,
        summary=f"step {seq}",
        data={"n": seq},
    )


async def make_task(store: MemoryTaskStore, *, user: str = "user-a", events: int = 0) -> str:
    record = await store.create_task(spec(user), owner=user, title="Dark mode")
    if events:
        await store.append_events(record.id, [event(record.id, n) for n in range(1, events + 1)])
    return record.id


def parse_sse(text: str) -> list[dict[str, str]]:
    messages: list[dict[str, str]] = []
    for block in text.split("\n\n"):
        fields: dict[str, str] = {}
        for line in block.splitlines():
            if line.startswith(":"):
                continue
            name, _, value = line.partition(": ")
            fields[name] = value
        if fields:
            messages.append(fields)
    return messages


# ------------------------------------------------------------------------------------------------- auth


async def test_get_task_signed_by_its_owner(superfill: Superfill, store: MemoryTaskStore) -> None:
    task_id = await make_task(store)
    response = await superfill.get(f"/v1/tasks/{task_id}")
    assert response.status_code == 200
    body = response.json()
    assert body["id"] == task_id and body["status"] == "queued" and body["owner"] == "user-a"


async def test_other_users_task_is_404(superfill: Superfill, store: MemoryTaskStore) -> None:
    task_id = await make_task(store)
    assert (await superfill.get(f"/v1/tasks/{task_id}", user="user-b")).status_code == 404
    assert (await superfill.get(f"/v1/tasks/{task_id}/events", user="user-b")).status_code == 404
    assert (await superfill.get(f"/v1/tasks/{task_id}/stream", user="user-b")).status_code == 404
    assert (await superfill.get("/v1/tasks/no-such-task")).status_code == 404


async def test_unsigned_replayed_or_tampered_reads_get_401(superfill: Superfill, store: MemoryTaskStore) -> None:
    task_id = await make_task(store)
    target = f"/v1/tasks/{task_id}"
    assert (await superfill.client.get(target)).status_code == 401
    # A signature made for user-a does not work with another user's header...
    headers = superfill.v1_headers("GET", target, user="user-a")
    assert (await superfill.client.get(target, headers={**headers, "X-Superfill-User": "user-b"})).status_code == 401
    # ...nor for another path or query.
    events = superfill.v1_headers("GET", f"{target}/events?after=0")
    assert (await superfill.client.get(f"{target}/events?after=5", headers=events)).status_code == 401
    wrong = superfill.v1_headers("GET", target, secret=WRONG_SECRET)
    assert (await superfill.client.get(target, headers=wrong)).status_code == 401
    superfill.clock.advance(-400)
    stale = superfill.v1_headers("GET", target)
    superfill.clock.advance(400)
    assert (await superfill.client.get(target, headers=stale)).status_code == 401


# ------------------------------------------------------------------------------------------------- tasks and events


async def test_list_tasks_is_per_user(superfill: Superfill, store: MemoryTaskStore) -> None:
    mine = await make_task(store)
    await make_task(store, user="user-b")
    response = await superfill.get("/v1/tasks?repository=acme/web&limit=5")
    assert response.status_code == 200
    assert [t["id"] for t in response.json()["tasks"]] == [mine]


async def test_events_after_seq(superfill: Superfill, store: MemoryTaskStore) -> None:
    task_id = await make_task(store, events=5)
    response = await superfill.get(f"/v1/tasks/{task_id}/events?after=3")
    assert response.status_code == 200
    body = response.json()
    assert [e["seq"] for e in body["events"]] == [4, 5]
    assert body["last_event_seq"] == 5 and body["status"] == "queued"
    assert body["events"][0]["data"] == {"n": 4}


# ------------------------------------------------------------------------------------------------- SSE


async def test_stream_of_a_finished_task_sends_every_event_then_end(
    superfill: Superfill, store: MemoryTaskStore
) -> None:
    task_id = await make_task(store, events=3)
    await store.update_task(task_id, status=TaskStatus.succeeded)
    response = await superfill.get(f"/v1/tasks/{task_id}/stream")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    messages = parse_sse(response.text)
    assert [m.get("id") for m in messages] == ["1", "2", "3", None]
    assert json.loads(messages[0]["data"])["summary"] == "step 1"
    assert messages[-1]["event"] == "end"
    assert json.loads(messages[-1]["data"]) == {"status": "succeeded", "last_event_seq": 3}


async def test_stream_resumes_from_last_event_id(superfill: Superfill, store: MemoryTaskStore) -> None:
    task_id = await make_task(store, events=6)
    await store.update_task(task_id, status=TaskStatus.failed)
    resumed = await superfill.get(f"/v1/tasks/{task_id}/stream", **{"Last-Event-ID": "4"})
    assert [m.get("id") for m in parse_sse(resumed.text)] == ["5", "6", None]
    by_query = await superfill.get(f"/v1/tasks/{task_id}/stream?after=5")
    assert [m.get("id") for m in parse_sse(by_query.text)] == ["6", None]


async def test_stream_follows_a_running_task_until_it_ends(superfill: Superfill, store: MemoryTaskStore) -> None:
    task_id = await make_task(store, events=1)

    async def worker() -> None:
        for seq in (2, 3):
            await asyncio.sleep(0.05)
            await store.append_events(task_id, [event(task_id, seq)])
        await store.append_events(task_id, [event(task_id, 4)])
        await store.update_task(task_id, status=TaskStatus.succeeded)

    response, _ = await asyncio.wait_for(
        asyncio.gather(superfill.get(f"/v1/tasks/{task_id}/stream", **{"Last-Event-ID": "1"}), worker()), timeout=10
    )
    messages = parse_sse(response.text)
    assert [m.get("id") for m in messages] == ["2", "3", "4", None]
    assert messages[-1]["event"] == "end"


# ------------------------------------------------------------------------------------------------- ops


async def test_healthz_readyz_and_metrics(superfill: Superfill, store: MemoryTaskStore) -> None:
    assert (await superfill.client.get("/healthz")).json() == {"status": "ok"}
    assert (await superfill.client.get("/readyz")).json() == {"status": "ready"}
    first = await make_task(store)
    await make_task(store)
    await store.update_task(first, status=TaskStatus.running_agent)
    metrics = await superfill.client.get("/metrics")
    assert metrics.status_code == 200
    assert metrics.headers["content-type"].startswith("text/plain")
    lines = metrics.text.splitlines()
    assert "codefactory_jobs_pending 2" in lines
    assert 'codefactory_tasks{status="queued"} 1' in lines
    assert 'codefactory_tasks{status="running_agent"} 1' in lines
    assert 'codefactory_tasks{status="succeeded"} 0' in lines


class BrokenStore(MemoryTaskStore):
    async def pending_jobs(self) -> int:
        raise ConnectionError("database down")


async def test_readyz_is_503_when_the_store_is_unreachable(settings: Settings) -> None:
    app = create_app(settings, BrokenStore())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        assert (await client.get("/healthz")).status_code == 200
        response = await client.get("/readyz")
    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}


def test_create_app_needs_the_superfill_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CF_SUPERFILL_SECRET", raising=False)
    with pytest.raises(ConfigError) as caught:
        create_app(Settings(_env_file=None), MemoryTaskStore())  # pyright: ignore[reportCallIssue]
    assert caught.value.code == "superfill_secret_missing"


@pytest.mark.parametrize("last", ["9" * 5000, "99999999999", "²", "-1", "4\t", "x", "0x4"])
async def test_an_odd_last_event_id_never_breaks_the_stream(
    superfill: Superfill, store: MemoryTaskStore, last: str
) -> None:
    task_id = await make_task(store, events=2)
    await store.update_task(task_id, status=TaskStatus.failed)
    answer = await superfill.get(
        f"/v1/tasks/{task_id}/stream?after=1", **cast(dict[str, str], {"Last-Event-ID": last.encode("latin-1")})
    )
    assert answer.status_code == 200
    assert parse_sse(answer.text)[-1]["event"] == "end"


async def test_event_numbers_larger_than_any_event_are_refused(superfill: Superfill, store: MemoryTaskStore) -> None:
    task_id = await make_task(store, events=1)
    assert (await superfill.get(f"/v1/tasks/{task_id}/events?after={2**40}")).status_code == 422
    assert (await superfill.get(f"/v1/tasks/{task_id}/stream?after={2**40}")).status_code == 422
