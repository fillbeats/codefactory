"""Database migrations (Alembic), runnable as ``uv run python -m codefactory.store.migrate``.

    python -m codefactory.store.migrate                    # upgrade to the newest revision
    python -m codefactory.store.migrate upgrade head --sql # print the SQL instead of running it
    python -m codefactory.store.migrate downgrade base     # drop everything (development only)
    python -m codefactory.store.migrate current            # show the database's revision

The URL comes from ``--url`` or ``CF_DATABASE_URL`` (``Settings.database_url``). It is handed to Alembic in memory
only; it is never logged or written to a file. When ``CF_LIVE_DATABASE_URL`` is set, an upgrade also makes the live
gateway's own account, which can do only what that process does (``live_role.py``).
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from importlib import resources

from alembic import command
from alembic.config import Config

from codefactory.core import ConfigError, Settings, configure_logging, get_logger
from codefactory.store.live_role import grant_live_role

_log = get_logger("codefactory.store.migrate")


def alembic_config(database_url: str) -> Config:
    """An Alembic config for this package's migrations, without an ini file."""
    config = Config()
    config.set_main_option("script_location", str(resources.files("codefactory.store") / "migrations"))
    config.attributes["database_url"] = database_url
    return config


def upgrade(database_url: str, revision: str = "head", *, sql: bool = False) -> None:
    """Upgrade the database to ``revision``. Synchronous: call it with ``asyncio.to_thread`` from async code."""
    command.upgrade(alembic_config(database_url), revision, sql=sql)


def downgrade(database_url: str, revision: str) -> None:
    command.downgrade(alembic_config(database_url), revision)


def _parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m codefactory.store.migrate", description="Run Code Factory database migrations."
    )
    parser.add_argument("action", nargs="?", default="upgrade", choices=["upgrade", "downgrade", "current"])
    parser.add_argument("revision", nargs="?", default=None, help="Target revision (upgrade: head by default).")
    parser.add_argument("--url", default=None, help="Database URL; default CF_DATABASE_URL.")
    parser.add_argument("--sql", action="store_true", help="upgrade only: print the SQL instead of running it.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse(sys.argv[1:] if argv is None else argv)
    settings = Settings()
    configure_logging(settings)
    url = args.url or (settings.database_url.get_secret_value() if settings.database_url else None)
    if not url:
        error = ConfigError("database_not_configured", "Set CF_DATABASE_URL or pass --url.")
        _log.error("migrate.failed", code=error.code, message=error.message)
        return 2
    if args.action == "upgrade":
        upgrade(url, args.revision or "head", sql=args.sql)
        if settings.live_database_url and not args.sql and args.revision in (None, "head"):
            try:
                asyncio.run(grant_live_role(url, settings.live_database_url.get_secret_value()))
            except ConfigError as error:
                _log.error("migrate.failed", code=error.code, message=error.message)
                return 2
    elif args.action == "downgrade":
        if not args.revision:
            _log.error("migrate.failed", code="revision_required", message="downgrade needs a target revision.")
            return 2
        downgrade(url, args.revision)
    else:
        command.current(alembic_config(url))
    _log.info("migrate.done", action=args.action, revision=args.revision)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
