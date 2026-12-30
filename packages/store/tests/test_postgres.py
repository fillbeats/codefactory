"""What only Postgres can show: concurrent claims, the migrations, the schema matching ``schema.py``.

Runs under ``-m docker`` against the throwaway container from ``conftest.py``.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
from collections.abc import AsyncIterator
from datetime import timedelta

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Connection, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from codefactory.contracts import Delivery, GitHubRepoSource, LiveState, TaskSpec, TaskStatus
from codefactory.core import ConfigError, new_id
from codefactory.core.testing import FakeClock
from codefactory.store import Job, LiveLink, PostgresTaskStore
from codefactory.store.live_role import grant_live_role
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


# ------------------------------------------------------------------ the live gateway's own account (D-51)


def as_user(url: str, name: str, password: str) -> str:
    return make_url(url).set(username=name, password=password).render_as_string(hide_password=False)


async def test_the_live_gateways_account_can_do_what_it_does_and_nothing_else(
    pg: PostgresTaskStore, postgres_url: str, clock: FakeClock
) -> None:
    record = await pg.create_task(spec("user-a"), owner="user-a", title="t")
    live = LiveState.model_validate(
        {
            "token": "a" * 32,
            "app": {"sandbox_id": "s", "port": 3000, "title": "App", "upstream_url": "http://127.0.0.1:1"},
            "started_at": clock.now(),
            "expires_at": clock.now() + timedelta(minutes=30),
            "ends_at": clock.now() + timedelta(hours=3),
        }
    )
    await pg.set_live(record.id, live)
    await pg.put_user_settings("user-a", {"live_idle_minutes": 10})
    live_url = as_user(postgres_url, "codefactory_live", "not 'only' %L letters\\")
    for _ in range(2):  # each migration run sets it again
        assert await grant_live_role(postgres_url, live_url) == "codefactory_live"

    gateway = PostgresTaskStore.connect(live_url, clock=clock)
    try:
        assert await gateway.live_link("a" * 32) == LiveLink(task_id=record.id, owner="user-a", live=live)
        assert await gateway.keep_live("a" * 32, live.expires_at + timedelta(minutes=5))
        assert (await gateway.get_user_settings("user-a"))[0] == {"live_idle_minutes": 10}
        tables = [*metadata.tables, "alembic_version"]
        forbidden = [
            "SELECT spec FROM tasks",
            "SELECT * FROM tasks",
            "SELECT result FROM tasks",
            *(f"TABLE {table}" for table in tables if table != "user_settings"),
            "UPDATE tasks SET owner = 'me'",
            "UPDATE tasks SET status = 'pushing'",
            "UPDATE tasks SET live_token = 'x'",
            """UPDATE user_settings SET "values" = '{}'""",
            *(f"TRUNCATE {table}" for table in tables),
            *(f"DROP TABLE {table}" for table in tables),
            "DELETE FROM tasks",
            "DELETE FROM user_settings",
            "INSERT INTO jobs SELECT * FROM jobs",
            "CREATE TABLE mine (a int)",
            "CREATE ROLE more",
            "ALTER ROLE codefactory_live SUPERUSER",
            f"SET ROLE {make_url(postgres_url).username}",
            "SELECT pg_read_file('/etc/passwd')",
            "COPY user_settings TO PROGRAM 'id'",
            "SELECT rolpassword FROM pg_authid",
        ]
        for statement in forbidden:
            with pytest.raises(DBAPIError, match=r"(?i)permission denied|must be owner|denied to"):
                async with gateway.engine.begin() as conn:
                    await conn.exec_driver_sql(statement)
    finally:
        await gateway.close()
    assert (await pg.get_task(record.id)) is not None


async def test_its_rights_shrink_to_these_and_its_password_is_in_no_statement(postgres_url: str) -> None:
    await grant_live_role(postgres_url, as_user(postgres_url, "live_two", "first"))
    engine = create_async_engine(postgres_url)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("GRANT SELECT ON workspace_secrets TO live_two"))
            await conn.execute(text("GRANT UPDATE (owner) ON tasks TO live_two"))
        await grant_live_role(postgres_url, as_user(postgres_url, "live_two", "second"))
        async with engine.connect() as conn:
            query = "SELECT has_table_privilege('live_two', 'workspace_secrets', 'SELECT') OR has_column_privilege('live_two', 'tasks', 'owner', 'UPDATE')"  # noqa: E501
            assert (await conn.scalar(text(query))) is False
            stored = await conn.scalar(text("SELECT rolpassword FROM pg_authid WHERE rolname = 'live_two'"))
    finally:
        await engine.dispose()
    assert isinstance(stored, str) and stored.startswith("SCRAM-SHA-256$4096:")
    salt = base64.b64decode(stored.split(":")[1].split("$")[0])
    client = hmac.digest(hashlib.pbkdf2_hmac("sha256", b"second", salt, 4096), b"Client Key", "sha256")
    assert stored.split("$")[2].split(":")[0] == base64.b64encode(hashlib.sha256(client).digest()).decode()


async def test_an_account_that_would_take_away_the_owners_rights_is_refused(postgres_url: str) -> None:
    owner = make_url(postgres_url).username or ""
    for name, code in ((owner, "live_database_same_user"), ("Live; DROP", "live_database_url_invalid")):
        with pytest.raises(ConfigError) as raised:
            await grant_live_role(postgres_url, as_user(postgres_url, name, "x"))
        assert raised.value.code == code
