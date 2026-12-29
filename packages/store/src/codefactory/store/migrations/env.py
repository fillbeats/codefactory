"""Alembic environment for the Code Factory store. Run through ``python -m codefactory.store.migrate``.

The database URL comes from ``config.attributes["database_url"]`` (set by ``codefactory.store.migrate``), never from
an ini file, so a password in the URL is never written anywhere.
"""

from __future__ import annotations

import asyncio

from alembic import context
from sqlalchemy import Connection
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from codefactory.store.postgres import async_database_url
from codefactory.store.schema import metadata


def _configure_and_run(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


async def _run_online(url: str) -> None:
    engine = create_async_engine(async_database_url(url), poolclass=NullPool, hide_parameters=True)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(_configure_and_run)
    finally:
        await engine.dispose()


def _main() -> None:
    url = context.config.attributes.get("database_url")
    if not isinstance(url, str) or not url:
        raise RuntimeError("codefactory.store.migrate must set config.attributes['database_url']")
    if context.is_offline_mode():
        context.configure(url=async_database_url(url), target_metadata=metadata, literal_binds=True)
        with context.begin_transaction():
            context.run_migrations()
    else:
        asyncio.run(_run_online(url))


_main()
