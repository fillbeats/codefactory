"""What only Postgres can show: concurrent claims, the migrations, the schema matching ``schema.py``.

Runs under ``-m docker`` against the throwaway container from ``conftest.py``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Connection, inspect, text
from sqlalchemy.ext.asyncio import create_async_engine

from codefactory.contracts import Delivery, GitHubRepoSource, TaskSpec, TaskStatus
from codefactory.core import new_id
from codefactory.core.testing import FakeClock
from codefactory.store import Job, PostgresTaskStore
from codefactory.store.migrate import downgrade, main, upgrade
from codefactory.store.schema import metadata

pytestmark = pytest.mark.docker


def spec(user: str) -> TaskSpec:
    return TaskSpec(
        id=new_id(),
        prompt="Add a dark mode toggle",
        repo=GitHubRepoSource(repository="acme/web", user_id=user, connection_id="conn-1"),
        delivery=Delivery(mode="pull_request"),
    )


@pytest.fixture
async def pg(postgres_url: str, clock: FakeClock) -> AsyncIterator[PostgresTaskStore]:
    store = PostgresTaskStore.connect(postgres_url, clock=clock, pool_size=20)
    async with store.engine.begin() as conn:
        await conn.execute(text("TRUNCATE tasks, task_events, jobs, workspace_secrets"))
    try:
        yield store
    finally:
        await store.close()


async def test_concurrent_claims_never_hand_out_a_job_twice(pg: PostgresTaskStore) -> None:
    for n in range(12):
        await pg.create_task(spec(f"user-{n}"), owner=f"user-{n}", title="t")
    claims = await asyncio.gather(*(pg.claim_job(worker_id=f"w{n}", lease_s=30, per_user_running=1) for n in range(16)))
    jobs = [job for job in claims if job is not None]
    assert len(jobs) == 12
    assert len({job.id for job in jobs}) == 12


async def test_concurrent_claims_keep_the_per_user_limit(pg: PostgresTaskStore) -> None:
    for _ in range(6):
        await pg.create_task(spec("user-a"), owner="user-a", title="t")
    claims = await asyncio.gather(*(pg.claim_job(worker_id=f"w{n}", lease_s=30, per_user_running=2) for n in range(8)))
    jobs: list[Job] = [job for job in claims if job is not None]
    assert len(jobs) == 2
    assert await pg.pending_jobs() == 4


async def test_concurrent_approvals_enqueue_one_deliver_job(pg: PostgresTaskStore) -> None:
    record = await pg.create_task(spec("user-a"), owner="user-a", title="t")
    job = await pg.claim_job(worker_id="w1", lease_s=30, per_user_running=1)
    assert job is not None
    await pg.update_task(record.id, status=TaskStatus.awaiting_approval)
    await pg.complete_job(job.id, worker_id="w1")
    results = await asyncio.gather(*(pg.approve(record.id) for _ in range(8)))
    assert {r.status for r in results} == {TaskStatus.pushing}
    assert await pg.pending_jobs() == 1


async def test_concurrent_retries_of_one_call_create_one_task(pg: PostgresTaskStore) -> None:
    results = await asyncio.gather(
        *(pg.create_task(spec("user-a"), owner="user-a", title="t", call_id="call-1") for _ in range(8))
    )
    assert len({r.id for r in results}) == 1
    assert await pg.pending_jobs() == 1


async def test_schema_from_migrations_matches_schema_py(pg: PostgresTaskStore) -> None:
    def diff(conn: Connection) -> list[object]:
        return list(compare_metadata(MigrationContext.configure(conn, opts={"compare_type": True}), metadata))

    async with pg.engine.connect() as conn:
        assert await conn.run_sync(diff) == []


async def test_migrations_downgrade_and_upgrade_cleanly(postgres_url: str) -> None:
    database = f"cf_migrate_{new_id().replace('-', '')[:12]}"
    admin = create_async_engine(postgres_url, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as conn:
            await conn.execute(text(f'CREATE DATABASE "{database}"'))
        url = postgres_url.rsplit("/", 1)[0] + f"/{database}"
        await asyncio.to_thread(upgrade, url)
        await asyncio.to_thread(downgrade, url, "base")
        assert await asyncio.to_thread(main, ["upgrade", "--url", url]) == 0

        target = create_async_engine(url)
        try:
            async with target.connect() as conn:
                tables = await conn.run_sync(lambda sync: set(inspect(sync).get_table_names()))
                revision = (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one()
        finally:
            await target.dispose()
        assert {"tasks", "task_events", "jobs", "workspace_secrets"} <= tables
        assert revision == "0004"
    finally:
        async with admin.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)'))
        await admin.dispose()
