"""Which errors of the store mean "the database is away for now": asyncpg's own, translated by SQLAlchemy as a query
does it. No database is needed."""

from __future__ import annotations

from typing import Any, cast

import asyncpg  # pyright: ignore[reportMissingTypeStubs]
import asyncpg.exceptions as pg  # pyright: ignore[reportMissingTypeStubs]
import pytest
from sqlalchemy.dialects.postgresql.asyncpg import AsyncAdapt_asyncpg_dbapi, dialect
from sqlalchemy.exc import DBAPIError

from codefactory.store import PostgresTaskStore, unreachable


def as_a_query_raises_it(error: Exception) -> BaseException:
    dbapi = cast(Any, AsyncAdapt_asyncpg_dbapi)(asyncpg)
    table: dict[type, Any] = dbapi._asyncpg_error_translate
    kind = next(k for k in type(error).__mro__ if k in table)
    try:
        translated = table[kind](error.args[0], error)
    except TypeError:
        translated = table[kind](error.args[0])
    translated.__cause__ = error
    make = cast(Any, DBAPIError).instance
    return make("UPDATE", {}, translated, dbapi.Error, connection_invalidated=False, dialect=cast(Any, dialect)())


@pytest.mark.parametrize(
    ("kind", "away"),
    [
        (pg.DiskFullError, True),
        (pg.OutOfMemoryError, True),
        (pg.TooManyConnectionsError, True),
        (pg.AdminShutdownError, True),
        (pg.CannotConnectNowError, True),
        (pg.ConnectionFailureError, True),
        (pg.ReadOnlySQLTransactionError, True),  # after a failover, until the new server is the main one
        (pg.UniqueViolationError, False),
        (pg.NotNullViolationError, False),
        (pg.UndefinedColumnError, False),
        (pg.InvalidTransactionStateError, False),
    ],
)
def test_what_the_database_says(kind: type[Exception], away: bool) -> None:
    assert unreachable(kind("x")) is away
    assert unreachable(as_a_query_raises_it(kind("x"))) is away


async def test_a_network_that_drops_everything_is_noticed() -> None:
    store = PostgresTaskStore.connect("postgresql://u:p@127.0.0.1:1/x")
    given: dict[str, Any] = {}
    engine = store.engine.sync_engine
    engine.dialect.connect = lambda *_a, **kw: given.update(kw) or (_ for _ in ()).throw(OSError("away"))  # type: ignore[method-assign]
    with pytest.raises(OSError, match="away"):
        async with store.engine.connect():
            pass
    assert 0 < given["command_timeout"] <= 120
