"""The machine tools (1.10.0, D-44): register, list, revoke, and running a task on one of the user's machines."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from codefactory.contracts.machines import fingerprint
from codefactory.core import Settings
from codefactory.core.machine_keys import MachineKey
from codefactory.core.testing import FakeClock
from codefactory.store import MemoryTaskStore

from .conftest import SECRET, Superfill
from .test_settings import profile
from .test_tools import CREATE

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
