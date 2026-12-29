"""``python -m codefactory.live``: serve the live gateway with uvicorn.

    CF_DATABASE_URL=postgresql+asyncpg://... python -m codefactory.live --port 8781
    python -m codefactory.live --memory      # development only: no worker can give it a live app

Every host under the live domain (``CF_LIVE_URL_TEMPLATE``, default ``http://{token}.live.localhost:8781/``) comes
here. In production, put TLS for ``*.<live domain>`` in front of it (Caddy, Cloudflare) and set the template to
``https://{token}.<live domain>/``.
"""

from __future__ import annotations

import argparse
import asyncio
import sys

import uvicorn

from codefactory.core import CodeFactoryError, ConfigError, Settings, configure_logging, get_logger
from codefactory.core.servers import limited_http
from codefactory.live.app import WS_MESSAGE_MAX, VisitorWebSocket, create_app, live_domain
from codefactory.store import MemoryTaskStore, PostgresTaskStore, TaskStore

_log = get_logger("codefactory.live.main")


def _parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m codefactory.live", description="Serve the live gateway.")
    parser.add_argument("--host", default="127.0.0.1", help="Interface to bind (default 127.0.0.1).")
    parser.add_argument("--port", type=int, default=8781, help="Port (default 8781).")
    parser.add_argument("--memory", action="store_true", help="Use an in-memory store (development only).")
    return parser.parse_args(argv)


def _store(settings: Settings, *, memory: bool) -> TaskStore:
    if memory:
        _log.warning("live.memory_store", note="an in-memory store has no live apps; no worker can see it")
        return MemoryTaskStore()
    url = settings.live_database_url or settings.database_url
    if url is None:
        raise ConfigError("database_not_configured", "Set CF_LIVE_DATABASE_URL, or pass --memory for development.")
    return PostgresTaskStore.connect(url.get_secret_value())


async def serve(settings: Settings, *, host: str, port: int, memory: bool) -> None:
    store = _store(settings, memory=memory)
    try:
        app = create_app(settings, store)
        # proxy_headers=False: X-Forwarded-* from the client is never trusted; the gateway sets its own.
        config = uvicorn.Config(
            app,
            host=host,
            port=port,
            # An app's answer that breaks off must break off for the visitor too: the gateway returns without ending it.
            http=limited_http(expected=["ASGI callable returned without completing response."]),
            log_config=None,
            access_log=False,
            proxy_headers=False,
            ws=VisitorWebSocket,
            ws_max_size=WS_MESSAGE_MAX,
            ws_per_message_deflate=False,  # a few KB could unpack to WS_MESSAGE_MAX, thousands of times
        )
        _log.info("live.listening", host=host, port=port, domain=live_domain(settings.live_url_template))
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
        _log.error("live.failed", code=error.code, message=error.message)
        return 2
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
