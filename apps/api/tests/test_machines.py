"""The machine tools (1.10.0, D-44): register, list, revoke, and running a task on one of the user's machines."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from codefactory.api.app import create_app
from codefactory.contracts import LocalApp, TaskStatus
from codefactory.contracts.machines import fingerprint
from codefactory.core import ConfigError, Settings
from codefactory.core.machine_keys import MachineKey
from codefactory.core.testing import FakeClock
from codefactory.store import MemoryTaskStore

from .conftest import SECRET, Superfill
from .test_settings import profile
from .test_tools import CREATE, result

GATEWAY = "https://machines.codefactory.example"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    profile(tmp_path, "claude-acp", model="acp-opus", budget=5.0, seconds=2400)
    return Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        superfill_secret=SecretStr(SECRET),
        github_git_url="https://github.com",
        profiles_dir=tmp_path,
        default_profile="claude-acp",
        machine_public_url=GATEWAY,
        machine_image="ghcr.io/example/codefactory-machine:1",
        machine_heartbeat_s=20,
    )


async def register(superfill: Superfill, name: str = "laptop", *, user: str = "user-a") -> dict[str, Any]:
    key = MachineKey.generate()
    got = await superfill.ok(
        "register_machine",
        {"name": name, "platform": "darwin-arm64", "public_key": key.public_key},
        user=user,
        connection_id=None,
    )
    machine: dict[str, Any] = got["data"]["machine"]
    assert machine["fingerprint"] == fingerprint(key.public_key)
    return machine


async def test_register_list_and_revoke(superfill: Superfill, store: MemoryTaskStore, clock: FakeClock) -> None:
    got = await superfill.ok(
        "register_machine",
        {"name": "  laptop\u0007 ", "platform": "darwin-arm64", "public_key": MachineKey.generate().public_key},
    )
    assert got["data"]["gateway_url"] == GATEWAY
    machine = got["data"]["machine"]
    assert machine["name"] == "laptop" and machine["online"] is False and machine["revoked"] is False
    assert "public_key" not in machine and "owner" not in machine
    await register(superfill, "laptop")  # same name again: made unique
    listed = await superfill.ok("list_machines", {})
    names = [m["name"] for m in listed["data"]["machines"]]
    assert sorted(names) == ["laptop", "laptop-2"]
    assert listed["data"]["install"] == {
        "script_url": f"{GATEWAY}/install.sh",
        "docker_image": "ghcr.io/example/codefactory-machine:1",
    }
    assert (await superfill.ok("list_machines", {}, user="user-b"))["data"]["machines"] == []

    # Online while the gateway keeps recording it; offline a few heartbeats later.
    await store.touch_machine(machine["id"], platform="darwin-arm64", mode="docker", version="0.1.0", slots=1)
    online = {m["id"]: m for m in (await superfill.ok("list_machines", {}))["data"]["machines"]}
    assert online[machine["id"]]["online"] is True and online[machine["id"]]["mode"] == "docker"
    clock.advance(120)
    later = {m["id"]: m for m in (await superfill.ok("list_machines", {}))["data"]["machines"]}
    assert later[machine["id"]]["online"] is False

    refused = await superfill.fail("revoke_machine", {"machine_id": machine["id"]}, user="user-b")
    assert refused["code"] == "not_found"
    revoked = await superfill.ok("revoke_machine", {"machine_id": machine["id"]})
    assert revoked["data"]["machine"]["revoked"] is True
    assert [m["name"] for m in (await superfill.ok("list_machines", {}))["data"]["machines"]] == ["laptop-2"]


async def test_a_bad_or_reused_key_is_refused(superfill: Superfill) -> None:
    bad = await superfill.tool("register_machine", {"name": "x", "platform": "linux", "public_key": "nope"})
    assert bad.json()["ok"] is False
    key = MachineKey.generate().public_key
    await superfill.ok("register_machine", {"name": "a", "platform": "linux", "public_key": key})
    again = await superfill.fail("register_machine", {"name": "b", "platform": "linux", "public_key": key}, user="u2")
    assert again["code"] == "key_in_use"


async def test_a_task_runs_on_the_machine_it_names_and_its_card_says_so(
    superfill: Superfill, store: MemoryTaskStore
) -> None:
    machine = await register(superfill, "Laptop")
    got = await superfill.ok("create_task", CREATE | {"machine": "laptop"})  # names match case-insensitively
    record = await store.get_task(got["data"]["task_id"])
    assert record is not None and record.spec.runs_on == machine["id"] and record.machine_id == machine["id"]
    card = got["card"]
    assert card["machine"] == "Laptop"
    assert f"codefactory run --id {record.id}" in card["detail"]
    assert "waits for the machine" in got["summary"]
    cloud = await superfill.ok("create_task", CREATE | {"machine": "cloud"})
    record = await store.get_task(cloud["data"]["task_id"])
    assert record is not None and record.spec.runs_on is None and "machine" not in cloud["card"]


async def test_an_unknown_machine_is_refused_with_the_users_machines(superfill: Superfill) -> None:
    await register(superfill, "laptop")
    refused = await superfill.fail("create_task", CREATE | {"machine": "desktop"})
    assert refused["code"] == "unknown_machine" and '"laptop"' in refused["message"]
    other = await register(superfill, "theirs", user="user-b")
    refused = await superfill.fail("explain_code", {"repository": "acme/web", "machine": other["id"]})
    assert refused["code"] == "unknown_machine"


async def test_the_settings_choose_where_tasks_run(superfill: Superfill, store: MemoryTaskStore) -> None:
    machine = await register(superfill, "laptop")
    form = (await superfill.ok("get_settings", {}, connection_id=None))["data"]
    fields = {f["key"]: f for f in form["fields"]}
    assert fields["run_on"]["group"] == "Agent" and form["values"]["run_on"] == "cloud"
    assert [o["value"] for o in fields["run_on"]["options"]] == ["cloud", machine["id"]]
    await superfill.ok("save_settings", {"values": {"run_on": machine["id"]}})
    got = await superfill.ok("explain_code", {"repository": "acme/web", "question": "What is this?"})
    record = await store.get_task(got["data"]["task_id"])
    assert record is not None and record.spec.runs_on == machine["id"]
    # The machine goes: its saved choice falls back to the cloud instead of failing every task.
    await superfill.ok("revoke_machine", {"machine_id": machine["id"]})
    got = await superfill.ok("create_task", CREATE)
    record = await store.get_task(got["data"]["task_id"])
    assert record is not None and record.spec.runs_on is None


async def test_machines_off_on_this_server(store: MemoryTaskStore, clock: FakeClock, tmp_path: Path) -> None:
    import httpx

    from codefactory.api.app import create_app
    from codefactory.api.v1 import StreamSettings

    off = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        superfill_secret=SecretStr(SECRET),
        github_git_url="https://github.com",
        profiles_dir=tmp_path,
    )
    app = create_app(off, store, clock=clock, stream=StreamSettings(poll_s=0.01, heartbeat_s=15, max_s=30))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://cf.test") as client:
        superfill = Superfill(client=client, clock=clock)
        refused = await superfill.fail(
            "register_machine", {"name": "x", "platform": "linux", "public_key": MachineKey.generate().public_key}
        )
        assert refused["code"] == "machines_not_enabled"
        assert (await superfill.fail("create_task", CREATE | {"machine": "x"}))["code"] == "machines_not_enabled"
        form = (await superfill.ok("get_settings", {}, connection_id=None))["data"]
        assert "run_on" not in {f["key"] for f in form["fields"]}


# ------------------------------------------------------------------------------------- apps on the user's computer


APP = "http://app-0123456789abcdef.localhost:55012/"


async def with_app(
    superfill: Superfill, store: MemoryTaskStore, clock: FakeClock, machine: dict[str, Any], tool: str = "run_app"
) -> str:
    payload = {"repository": "acme/web", "machine": "laptop"} if tool == "run_app" else {**CREATE, "machine": "laptop"}
    task_id = (await superfill.ok(tool, payload))["data"]["task_id"]
    app = LocalApp(port=5173, title="Portfolio", url=APP, ends_at=clock.now() + timedelta(hours=3))
    done = result(task_id).model_copy(update={"summary": "Open /login.", "local_app": app})
    await store.update_task(task_id, status=TaskStatus.succeeded, result=done)
    await store.touch_machine(machine["id"], platform="darwin-arm64", mode="docker", version="0.2.0", slots=1)
    return task_id


async def test_an_app_on_the_users_computer_is_on_the_card_while_that_computer_is_connected(
    superfill: Superfill, store: MemoryTaskStore, clock: FakeClock
) -> None:
    machine = await register(superfill)
    task_id = await with_app(superfill, store, clock, machine)
    record = await store.get_task(task_id)
    assert record is not None and record.spec.runs_on == machine["id"]
    got = await superfill.ok("get_task", {"task_id": task_id})
    assert got["card"]["live"] == {
        "url": APP,
        "title": "Portfolio",
        "port": 5173,
        "expires_at": (clock.now() + timedelta(hours=3)).isoformat(),
        "machine": "laptop",
    }
    assert got["data"]["live"] == got["card"]["live"] and got["card"]["detail"] == "Open /login."
    assert got["card"]["machine"] == "laptop"  # on every refresh, not only when the task was made
    assert 'on the user\'s computer "laptop"' in got["summary"] and "opens only there" in got["summary"]
    clock.advance(120)  # codefactory was stopped there, and the app with it
    later = await superfill.ok("get_task", {"task_id": task_id})
    assert "live" not in later["card"] and "live" not in later["data"]


async def test_an_app_past_its_time_or_of_a_removed_computer_is_not_shown(
    superfill: Superfill, store: MemoryTaskStore, clock: FakeClock
) -> None:
    machine = await register(superfill)
    task_id = await with_app(superfill, store, clock, machine, tool="create_task")
    assert "live" in (await superfill.ok("get_task", {"task_id": task_id}))["card"]
    clock.advance(3 * 3600)
    await store.touch_machine(machine["id"], platform="darwin-arm64", mode="docker", version="0.2.0", slots=1)
    assert "live" not in (await superfill.ok("get_task", {"task_id": task_id}))["card"]
    task_id = await with_app(superfill, store, clock, machine)
    await superfill.ok("revoke_machine", {"machine_id": machine["id"]})
    assert "live" not in (await superfill.ok("get_task", {"task_id": task_id}))["card"]


async def test_run_app_needs_a_command_that_keeps_apps(superfill: Superfill, store: MemoryTaskStore) -> None:
    """An older one ran the task and said "your app is running", with nothing to open."""
    machine = await register(superfill)
    here: dict[str, Any] = {"platform": "linux", "mode": "docker", "slots": 1}
    await store.touch_machine(machine["id"], version="0.1.0", **here)
    refused = await superfill.fail("run_app", {"repository": "acme/web", "machine": "laptop"})
    assert refused["code"] == "machine_outdated" and f"{GATEWAY}/install.sh" in refused["message"]
    await superfill.ok("save_settings", {"values": {"run_on": machine["id"]}})  # only the default: the cloud then
    got = await superfill.ok("run_app", {"repository": "acme/web"})
    record = await store.get_task(got["data"]["task_id"])
    assert record is not None and record.spec.runs_on is None
    for branch, version in enumerate(("0.2.0", "0.10.1", "1.0", "0+unknown", None)):
        await store.touch_machine(machine["id"], version=version, **here)
        got = await superfill.ok("run_app", {"repository": "acme/web", "branch": f"b{branch}"})
        record = await store.get_task(got["data"]["task_id"])
        assert record is not None and record.spec.runs_on == machine["id"], version


async def test_run_app_needs_docker_on_the_machine(superfill: Superfill, store: MemoryTaskStore) -> None:
    machine = await register(superfill)
    await store.touch_machine(machine["id"], platform="linux", mode="host", version="0.2.0", slots=1)
    refused = await superfill.fail("run_app", {"repository": "acme/web", "machine": "laptop"})
    assert refused["code"] == "machine_without_docker" and "--mode docker" in refused["message"]
    await superfill.ok("save_settings", {"values": {"run_on": machine["id"]}})  # only the default: the cloud then
    got = await superfill.ok("run_app", {"repository": "acme/web"})
    record = await store.get_task(got["data"]["task_id"])
    assert record is not None and record.spec.runs_on is None
    await store.touch_machine(machine["id"], platform="linux", mode="docker", version="0.2.0", slots=1)
    got = await superfill.ok("run_app", {"repository": "acme/web", "branch": "x"})
    record = await store.get_task(got["data"]["task_id"])
    assert record is not None and record.spec.runs_on == machine["id"]


# ------------------------------------------------------------------- only users' own computers run tasks (D-85)


class TestWithoutACloud:
    @pytest.fixture
    def settings(self, settings: Settings) -> Settings:
        return settings.model_copy(update={"cloud_tasks": False})

    async def ran_on(self, store: MemoryTaskStore, got: dict[str, Any]) -> str | None:
        record = await store.get_task(got["data"]["task_id"])
        assert record is not None
        return record.spec.runs_on

    @pytest.mark.parametrize("asked", [{}, {"machine": "cloud"}])
    async def test_without_a_computer_the_user_hears_how_to_add_one(
        self, superfill: Superfill, store: MemoryTaskStore, asked: dict[str, str]
    ) -> None:
        for tool, payload in (
            ("create_task", CREATE),
            ("explain_code", {"repository": "acme/web", "question": "What does it do?"}),
            ("run_app", {"repository": "acme/web"}),
        ):
            refused = await superfill.fail(tool, payload | asked)
            assert refused["code"] == "no_machine" and "codefactory login" in refused["message"], tool
        assert await store.list_tasks(owner="user-a") == []

    async def test_the_only_computer_gets_every_task_and_the_only_connected_one_of_several(
        self, superfill: Superfill, store: MemoryTaskStore
    ) -> None:
        laptop = await register(superfill)
        assert await self.ran_on(store, await superfill.ok("create_task", CREATE)) == laptop["id"]  # it waits for it
        desk = await register(superfill, "desk")
        refused = await superfill.fail("create_task", CREATE | {"task": "Another one"})
        assert (
            refused["code"] == "which_machine" and '"desk"' in refused["message"] and '"laptop"' in refused["message"]
        )
        await store.touch_machine(desk["id"], platform="linux", mode="docker", version="0.2.0", slots=1)
        got = await superfill.ok("create_task", CREATE | {"task": "Another one"})
        assert await self.ran_on(store, got) == desk["id"]
        got = await superfill.ok("create_task", CREATE | {"task": "A third", "machine": "laptop"})
        assert await self.ran_on(store, got) == laptop["id"]
        await superfill.ok("save_settings", {"values": {"run_on": laptop["id"]}})
        got = await superfill.ok("create_task", CREATE | {"task": "A fourth"})
        assert await self.ran_on(store, got) == laptop["id"]
        await superfill.ok("revoke_machine", {"machine_id": laptop["id"]})  # what was chosen is gone
        got = await superfill.ok("create_task", CREATE | {"task": "A fifth"})
        assert await self.ran_on(store, got) == desk["id"]

    async def test_an_app_never_falls_back_to_a_cloud(self, superfill: Superfill, store: MemoryTaskStore) -> None:
        laptop = await register(superfill)
        await store.touch_machine(laptop["id"], platform="linux", mode="host", version="0.2.0", slots=1)
        refused = await superfill.fail("run_app", {"repository": "acme/web"})
        assert refused["code"] == "machine_without_docker" and "cloud" not in refused["message"]

    async def test_a_task_is_not_resumed_nowhere(self, superfill: Superfill, store: MemoryTaskStore) -> None:
        laptop = await register(superfill)
        got = await superfill.ok("create_task", CREATE)
        await superfill.ok("cancel_task", {"task_id": got["data"]["task_id"]})
        await superfill.ok("revoke_machine", {"machine_id": laptop["id"]})
        refused = await superfill.fail("resume_task", {"task_id": got["data"]["task_id"]})
        assert refused["code"] == "no_machine"

    async def test_the_plugin_page_offers_no_cloud(self, superfill: Superfill) -> None:
        laptop = await register(superfill)
        form = (await superfill.ok("get_settings", {}))["data"]
        (field,) = [f for f in form["fields"] if f["key"] == "run_on"]
        assert [o["value"] for o in field["options"]] == ["cloud", laptop["id"]]  # the value that means "no choice"
        assert "cloud" not in (field["help"] + field["options"][0]["label"]).lower()

    def test_it_does_not_start_where_nothing_could_run_a_task(self, settings: Settings, store: MemoryTaskStore) -> None:
        with pytest.raises(ConfigError) as refused:
            create_app(settings.model_copy(update={"machine_public_url": None}), store)
        assert refused.value.code == "nothing_runs_tasks"
