"""A real Postgres that is stopped, killed and started again while a worker runs tasks (D-68). A throwaway container of
its own: it never touches an existing database."""

from __future__ import annotations

import asyncio
import subprocess
import uuid
from collections.abc import AsyncIterator, Iterator
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from codefactory.contracts import TaskStatus
from codefactory.store import PostgresTaskStore, unreachable
from codefactory.store.migrate import upgrade
from codefactory.worker.worker import Worker, WorkerConfig

from .fakes import FakeDeliverer, RunnerFactory, github_spec
from .gateway_env import eventually, free_port

pytestmark = pytest.mark.docker


def docker(*args: str) -> str:
    return subprocess.run(  # noqa: S603
        ["docker", *args],  # noqa: S607
        capture_output=True, text=True, check=True, timeout=60,
    ).stdout.strip()  # fmt: skip


class Database:
    def __init__(self) -> None:
        self.name, port = f"cf-outage-test-{uuid.uuid4().hex[:10]}", free_port()
        self.url = f"postgresql://cf@127.0.0.1:{port}/cf"
        docker(
            "run", "--detach", "--name", self.name, "--env", "POSTGRES_HOST_AUTH_METHOD=trust", "--env",
            "POSTGRES_USER=cf", "--env", "POSTGRES_DB=cf", "--publish", f"127.0.0.1:{port}:5432", "postgres:16-alpine",
        )  # fmt: skip

    async def do(self, *args: str) -> None:
        await asyncio.to_thread(docker, *args, self.name)


@pytest.fixture
def database() -> Iterator[Database]:
    database = Database()
    try:
        yield database
    finally:
        docker("rm", "--force", "--volumes", database.name)


@pytest.fixture
async def store(database: Database) -> AsyncIterator[PostgresTaskStore]:
    def migrate() -> None:  # it runs a loop of its own
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(upgrade, database.url).result()

    async def migrated() -> bool:
        try:
            await asyncio.to_thread(migrate)
        except Exception as error:
            assert unreachable(error), repr(error)
            return False
        return True

    await eventually(migrated, within=60)
    store = PostgresTaskStore.connect(database.url)
    yield store
    await store.close()


async def test_what_a_lost_database_looks_like(database: Database, store: PostgresTaskStore) -> None:
    async def slow() -> None:
        async with store.engine.begin() as conn:
            await conn.execute(text("select pg_sleep(30)"))

    async def ask() -> bool:
        try:
            await store.get_task("x")
        except Exception as error:
            assert unreachable(error), repr(error)
            return False
        return True

    for end in (["stop", "--time", "5"], ["kill"]):
        asking = asyncio.create_task(slow())
        await asyncio.sleep(0.3)
        await database.do(*end)
        with pytest.raises(DBAPIError) as ended:
            await asyncio.wait_for(asking, 20)
        assert unreachable(ended.value)
        assert not await ask()
        await database.do("start")
        await eventually(ask, within=60)
    with pytest.raises(DBAPIError) as wrong:
        async with store.engine.begin() as conn:
            await conn.execute(text("select 1/0"))
    assert not unreachable(wrong.value) and not unreachable(KeyError("t"))


async def test_tasks_outlive_a_restart_of_the_database(database: Database, store: PostgresTaskStore) -> None:
    gate = asyncio.Event()
    factory, deliverer = RunnerFactory(gate=gate), FakeDeliverer()
    config = WorkerConfig(
        worker_id="w1", lease_s=3, poll_s=0.2, cancel_poll_s=0.2, slots=4, per_user_running=4, deliver_retry_s=0.2
    )
    worker = Worker(store=store, runner_factory=factory, deliverer=deliverer, config=config)
    ids = [f"t{n}" for n in range(4)]
    for task_id in ids:
        await store.create_task(github_spec(task_id, mode="branch", approval=False), owner="u1", title="t")
    stop = asyncio.Event()
    working = asyncio.create_task(worker.run_forever(stop))

    async def all_running() -> bool:
        return len(factory.made) == 4 and all(made.started.is_set() for made in factory.made)

    await eventually(all_running)
    await database.do("kill")
    gate.set()  # all four runs end now, with nowhere to write it down
    await asyncio.sleep(4)  # longer than their leases
    await database.do("start")

    async def all_delivered() -> bool:
        try:
            records = [await store.get_task(task_id) for task_id in ids]
        except Exception:
            return False
        return all(record is not None and record.status is TaskStatus.succeeded for record in records)

    await eventually(all_delivered, within=60)
    stop.set()
    await asyncio.wait_for(working, 20)
    assert len(factory.made) == 4 and sorted(deliverer.delivered) == ids
