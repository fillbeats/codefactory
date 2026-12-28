"""Fixtures for the store tests: one ``store`` fixture that is a memory store, and (under ``-m docker``) Postgres.

The Postgres store runs against a throwaway ``postgres:16-alpine`` container started for this test session, on a
port Docker assigns on 127.0.0.1, and removed afterwards. It never touches an existing database.
"""

from __future__ import annotations

import shutil
import subprocess
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import text

from codefactory.core.testing import FakeClock
from codefactory.store import MemoryTaskStore, PostgresTaskStore, TaskStore
from codefactory.store.migrate import upgrade

POSTGRES_IMAGE = "postgres:16-alpine"
TEST_LABEL = "codefactory.test=store"


def _docker(*args: str, timeout: float = 120) -> str:
    done = subprocess.run(  # noqa: S603 - fixed arguments, no shell
        ["docker", *args],  # noqa: S607 - the docker CLI from PATH
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if done.returncode != 0:
        raise RuntimeError(f"docker {args[0]} failed: {done.stderr.strip()[:500]}")
    return done.stdout.strip()


@pytest.fixture(scope="session")
def postgres_url() -> Iterator[str]:
    """A migrated, empty Postgres in a container of its own. Removed when the session ends."""
    if shutil.which("docker") is None:
        pytest.skip("docker CLI not found")
    try:
        _docker("version", "--format", "{{.Server.Version}}", timeout=20)
    except (RuntimeError, subprocess.TimeoutExpired) as error:
        pytest.skip(f"Docker not reachable: {error}")
    name = f"cf-store-test-{uuid.uuid4().hex[:10]}"
    container = _docker(
        "run",
        "--detach",
        "--rm",
        "--name",
        name,
        "--label",
        TEST_LABEL,
        "--env",
        "POSTGRES_HOST_AUTH_METHOD=trust",  # no password: the port is bound to 127.0.0.1 and lives for one session
        "--env",
        "POSTGRES_USER=cf",
        "--env",
        "POSTGRES_DB=cf",
        "--publish",
        "127.0.0.1::5432",
        POSTGRES_IMAGE,
    )
    try:
        port = _docker("port", container, "5432/tcp").splitlines()[0].rsplit(":", 1)[1]
        deadline = time.monotonic() + 90
        while True:
            try:
                # Over TCP: the image's first, init-only server listens on the Unix socket alone.
                _docker("exec", container, "pg_isready", "-h", "127.0.0.1", "-U", "cf", "-d", "cf", timeout=10)
                break
            except (RuntimeError, subprocess.TimeoutExpired):
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.5)
        url = f"postgresql+asyncpg://cf@127.0.0.1:{port}/cf"
        # In a thread of its own: this fixture may be set up from inside the running event loop of an async fixture,
        # and the migration environment runs its own loop.
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(upgrade, url).result()
        yield url
    finally:
        _docker("rm", "--force", container, timeout=60)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture(params=["memory", pytest.param("postgres", marks=pytest.mark.docker)])
async def store(request: pytest.FixtureRequest, clock: FakeClock) -> AsyncIterator[TaskStore]:
    kind: str = request.param
    if kind == "memory":
        yield MemoryTaskStore(clock=clock)
        return
    url: str = request.getfixturevalue("postgres_url")
    postgres = PostgresTaskStore.connect(url, clock=clock)
    async with postgres.engine.begin() as conn:
        await conn.execute(text("TRUNCATE tasks, task_events, jobs, workspace_secrets, user_settings, machines"))
    try:
        yield postgres
    finally:
        await postgres.close()
