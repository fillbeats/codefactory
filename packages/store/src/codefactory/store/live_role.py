"""The live gateway's own database account (D-51), which can do only what that process does.

The live gateway faces the internet in front of code an agent wrote. With the deployment's own account, whoever broke
into it could read every task, prompt and answer, the machines and the encrypted secrets, and change them. This one
finds a live app by its token, moves its end forward and reads the users' settings (their idle time); see
``PostgresTaskStore.live_link`` and ``keep_live``.

``python -m codefactory.store.migrate`` makes it when ``CF_LIVE_DATABASE_URL`` is set, with the name and password of
that URL, and sets exactly these rights each time it runs.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from codefactory.core import ConfigError, get_logger
from codefactory.store.postgres import async_database_url

log = get_logger(__name__)

READS = {"tasks": ("id", "owner", "live", "live_token"), "user_settings": ("owner", "values", "updated_at")}
WRITES = {"tasks": ("live",)}
_NAME = re.compile(r"[a-z_][a-z0-9_]{0,62}")


def _verifier(password: str) -> str:
    """The password as Postgres stores it (SCRAM-SHA-256), so that it is never in a statement, which may be logged."""
    salt, rounds = secrets.token_bytes(16), 4096
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, rounds)
    stored = hashlib.sha256(hmac.digest(salted, b"Client Key", "sha256")).digest()
    server = hmac.digest(salted, b"Server Key", "sha256")
    encoded = [base64.b64encode(part).decode() for part in (salt, stored, server)]
    return f"SCRAM-SHA-256${rounds}:{encoded[0]}${encoded[1]}:{encoded[2]}"


def _account(database_url: str, live_url: str) -> tuple[str, str]:
    live, own = make_url(async_database_url(live_url)), make_url(async_database_url(database_url))
    if not live.username or not live.password or not _NAME.fullmatch(live.username):
        raise ConfigError(
            "live_database_url_invalid",
            "CF_LIVE_DATABASE_URL needs a user name (lower case letters, digits and _) and a password.",
        )
    if live.username == own.username:
        raise ConfigError(
            "live_database_same_user",
            "CF_LIVE_DATABASE_URL must name another user than CF_DATABASE_URL: this one's rights are taken away.",
        )
    if not str(live.password).isascii():
        raise ConfigError("live_database_url_invalid", "The password in CF_LIVE_DATABASE_URL must be ASCII.")
    return live.username, str(live.password)


async def grant_live_role(database_url: str, live_url: str) -> str:
    """Create or update the account and set its rights. ``database_url``: the tables' owner. Returns its name."""
    name, password = _account(database_url, live_url)
    engine = create_async_engine(async_database_url(database_url), poolclass=NullPool, hide_parameters=True)
    try:
        async with engine.begin() as conn:

            async def run(statement: str, **values: str) -> None:
                """``statement`` with its ``%I`` names and ``%L`` texts filled in by Postgres itself."""
                binds = "".join(f", CAST(:{key} AS text)" for key in values)
                filled = await conn.execute(
                    text(f"SELECT format(CAST(:statement AS text){binds})"), {"statement": statement, **values}
                )
                await conn.exec_driver_sql(filled.scalar_one())

            exists = await conn.scalar(text("SELECT 1 FROM pg_roles WHERE rolname = :name"), {"name": name})
            try:
                async with conn.begin_nested():
                    if not exists:
                        await run("CREATE ROLE %I", name=name)
                    await run(
                        "ALTER ROLE %I LOGIN NOCREATEDB NOCREATEROLE NOINHERIT PASSWORD %L",
                        name=name,
                        password=_verifier(password),
                    )
            except DBAPIError as error:
                if not exists:
                    raise ConfigError(
                        "live_database_user_missing",
                        f"The database does not let this account create users. Create {name} with the password of "
                        "CF_LIVE_DATABASE_URL yourself, then run this again: it sets the rights.",
                    ) from error
                log.warning("live_role_kept", role=name, note="its password could not be set here; the rights are")
            await run("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM %I", name=name)
            await run("GRANT USAGE ON SCHEMA public TO %I", name=name)
            for right, tables in (("SELECT", READS), ("UPDATE", WRITES)):
                for table, columns in tables.items():
                    listed = ", ".join(f'"{column}"' for column in columns)
                    await run(f'GRANT {right} ({listed}) ON "{table}" TO %I', name=name)
    finally:
        await engine.dispose()
    log.info("live_role_ready", role=name)
    return name
