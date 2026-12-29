"""``python -m codefactory.api``: serve the API with uvicorn.

    CF_DATABASE_URL=postgresql+asyncpg://... CF_SUPERFILL_SECRET=... python -m codefactory.api --port 8780
    CF_SUPERFILL_SECRET=... python -m codefactory.api --memory    # development only: tasks vanish on exit

Run the migrations first (``python -m codefactory.store.migrate``).
"""

from __future__ import annotations

import argparse
import asyncio
import sys

import uvicorn

from codefactory.api.app import create_app
from codefactory.core import CodeFactoryError, ConfigError, Settings, configure_logging, get_logger
from codefactory.core.servers import limited_http
from codefactory.store import MemoryTaskStore, PostgresTaskStore, TaskStore

_log = get_logger("codefactory.api.main")


def _parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m codefactory.api", description="Serve the Code Factory API.")
    parser.add_argument("--host", default="127.0.0.1", help="Interface to bind (default 127.0.0.1).")
    parser.add_argument("--port", type=int, default=8780, help="Port (default 8780).")
    parser.add_argument("--memory", action="store_true", help="Use an in-memory store (development only).")
    return parser.parse_args(argv)


def _store(settings: Settings, *, memory: bool) -> TaskStore:
    if memory:
        _log.warning("api.memory_store", note="tasks are kept in memory and lost on exit; no worker can see them")
        return MemoryTaskStore()
    if settings.database_url is None:
        raise ConfigError("database_not_configured", "Set CF_DATABASE_URL, or pass --memory for development.")
    return PostgresTaskStore.connect(settings.database_url.get_secret_value())


async def serve(settings: Settings, *, host: str, port: int, memory: bool) -> None:
    store = _store(settings, memory=memory)
    try:
        app = create_app(settings, store)
        config = uvicorn.Config(
            app,
            host=host,
            port=port,
            http=limited_http(),
            log_config=None,
            access_log=False,
            proxy_headers=False,
        )
        _log.info("api.listening", host=host, port=port)
        await uvicorn.Server(config).serve()
    finally:
        await store.close()


def main(argv: list[str] | None = None) -> int:
    args = _parse(sys.argv[1:] if argv is None else argv)
    settings = Settings()
    configure_logging(settings)
    try:
        asyncio.run(serve(settings, host=args.host, port=args.port, memory=args.memory))
    except CodeFactoryError as error:
        _log.error("api.failed", code=error.code, message=error.message)
        return 2
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
