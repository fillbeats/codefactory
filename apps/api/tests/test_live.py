"""Live apps on the task card (contracts 1.9.0): the link, while the app is live; nothing once it stopped."""

from __future__ import annotations

from datetime import timedelta

from codefactory.api.tools import ToolContext, run_app
from codefactory.contracts import LiveApp, LiveState, TaskStatus
from codefactory.contracts.tools import RunAppInput, ToolFailure, ToolRequest
from codefactory.core import Settings
from codefactory.core.testing import FakeClock
from codefactory.store import MemoryTaskStore

from .conftest import Superfill
from .test_tools import CREATE, result

TOKEN = "0123456789abcdef0123456789abcdef"  # noqa: S105 - a fake link token


def live_state(clock: FakeClock, **over: object) -> LiveState:
    now = clock.now()
    data: dict[str, object] = {
        "token": TOKEN,
        "app": LiveApp(port=5173, title="Portfolio", sandbox_id="sbx", upstream_url="http://127.0.0.1:55012"),
        "started_at": now,
        "expires_at": now + timedelta(minutes=30),
        "ends_at": now + timedelta(hours=3),
    }
    data.update(over)
    return LiveState.model_validate(data)


async def finished_with_live(superfill: Superfill, store: MemoryTaskStore, clock: FakeClock, **over: object) -> str:
    task_id = (await superfill.ok("create_task", CREATE))["data"]["task_id"]
    await store.update_task(task_id, status=TaskStatus.awaiting_approval, result=result(task_id))
    await store.set_live(task_id, live_state(clock, **over))
    return task_id


async def test_a_live_app_is_on_the_card_and_in_the_data_with_its_link(
    superfill: Superfill, store: MemoryTaskStore, clock: FakeClock
) -> None:
    task_id = await finished_with_live(superfill, store, clock)
    got = await superfill.ok("get_task", {"task_id": task_id})
    expected = {
        "url": f"http://{TOKEN}.live.localhost:8781/",
        "title": "Portfolio",
        "port": 5173,
        "expires_at": (clock.now() + timedelta(minutes=30)).isoformat(),
    }
    assert got["card"]["live"] == expected
    assert got["data"]["live"] == expected
    assert f"http://{TOKEN}.live.localhost:8781/" in got["summary"]
    assert "127.0.0.1" not in str(got) and "sbx" not in str(got)  # where it really runs is never shown


async def test_an_expired_or_stopped_live_app_is_gone_from_the_card(
    superfill: Superfill, store: MemoryTaskStore, clock: FakeClock
) -> None:
    expired = await finished_with_live(superfill, store, clock)
    clock.advance(31 * 60)
    assert "live" not in (await superfill.ok("get_task", {"task_id": expired}))["card"]
    stopped = await finished_with_live(superfill, store, clock, stopped_at=clock.now())
    got = await superfill.ok("get_task", {"task_id": stopped})
    assert "live" not in got["card"] and "live" not in got["data"]


async def test_a_task_without_a_live_app_has_the_card_it_always_had(
    superfill: Superfill, store: MemoryTaskStore
) -> None:
    task_id = (await superfill.ok("create_task", CREATE))["data"]["task_id"]
    await store.update_task(task_id, status=TaskStatus.awaiting_approval, result=result(task_id))
    got = await superfill.ok("get_task", {"task_id": task_id})
    assert "live" not in got["card"] and "live" not in got["data"]
    assert None not in got["card"].values()


async def test_the_summary_says_the_card_shows_the_screenshots(superfill: Superfill, store: MemoryTaskStore) -> None:
    """Asked for a screenshot of the dashboard, Superfill's model answered that it could not show images."""
    task_id = (await superfill.ok("create_task", CREATE))["data"]["task_id"]
    shots = result(task_id).model_copy(update={"previews": ["home-desktop.jpg", "home-mobile.jpg"]})
    await store.update_task(task_id, status=TaskStatus.awaiting_approval, result=shots)
    got = await superfill.ok("get_task", {"task_id": task_id})
    assert "2 screenshot(s)" in got["summary"] and "home-desktop.jpg" in got["summary"]
    assert "call get_task" in got["summary"]
    plain = (await superfill.ok("create_task", {**CREATE, "task": "Other"}))["data"]["task_id"]
    await store.update_task(plain, status=TaskStatus.awaiting_approval, result=result(plain))
    assert "screenshot" not in (await superfill.ok("get_task", {"task_id": plain}))["summary"]


RUN = {"repository": "acme/web", "branch": "codefactory/phase-2", "instructions": "It's in DemoCrm/, use npm run dev"}


async def test_run_app_starts_a_question_task_that_runs_the_branch_live(
    superfill: Superfill, store: MemoryTaskStore
) -> None:
    got = await superfill.ok("run_app", RUN)
    record = await store.get_task(got["data"]["task_id"])
    assert record is not None and record.spec.expect == "answer"  # nothing is committed or pushed
    assert record.spec.delivery.mode == "none"
    assert record.spec.repo.kind == "github" and record.spec.repo.base_branch == "codefactory/phase-2"
    assert "cf-live" in record.spec.prompt and "Do not change" in record.spec.prompt
    assert "It's in DemoCrm/, use npm run dev" in record.spec.prompt
    assert record.title == "Run acme/web (codefactory/phase-2) live"
    assert got["card"]["kind"] == "task" and got["card"]["status"] == "queued"


async def test_a_finished_run_app_shows_the_link_with_the_agents_notes(
    superfill: Superfill, store: MemoryTaskStore, clock: FakeClock
) -> None:
    task_id = (await superfill.ok("run_app", {"repository": "acme/web"}))["data"]["task_id"]
    notes = result(task_id).model_copy(update={"summary": "DemoCrm is running. Open /login; demo admin@demo.test."})
    await store.update_task(task_id, status=TaskStatus.succeeded, result=notes)
    without = await superfill.ok("get_task", {"task_id": task_id})
    assert without["card"]["kind"] == "text"  # no live app: the notes, as for any question
    await store.set_live(task_id, live_state(clock))
    got = await superfill.ok("get_task", {"task_id": task_id})
    assert got["card"]["kind"] == "task" and got["card"]["live"]["url"] == f"http://{TOKEN}.live.localhost:8781/"
    assert got["card"]["detail"].startswith("DemoCrm is running")


async def test_run_app_says_when_live_apps_have_no_address(store: MemoryTaskStore, clock: FakeClock) -> None:
    ctx = ToolContext(
        store=store,
        git_url="https://github.com",
        clock=clock,
        settings=Settings(superfill_url="https://superfill.acme.com"),
    )
    request = ToolRequest.model_validate(
        {"callId": "c", "user": {"id": "u"}, "connectionId": "x", "chatId": "chat", "input": RUN}
    )
    got = await run_app(ctx, request, RunAppInput(**RUN))
    assert isinstance(got, ToolFailure) and got.code == "live_apps_off" and "CF_LIVE_URL_TEMPLATE" in got.message
    assert await store.list_tasks(owner="u") == [], "no task runs for a link that could not be opened"


async def test_run_app_needs_a_github_connection(superfill: Superfill) -> None:
    got = await superfill.fail("run_app", {"repository": "acme/web"}, connection_id=None)
    assert got["code"] == "github_not_connected"
