"""``python -m codefactory.worker.machines``: run the machine gateway (D-44) until SIGTERM or Ctrl-C.

It listens on CF_MACHINE_BIND (default 127.0.0.1:8782) behind a TLS proxy that serves CF_MACHINE_PUBLIC_URL. On
shutdown every connected machine is told, and the tasks they were running go back to the queue; they continue when
the machines reconnect (they do so by themselves).
"""

from __future__ import annotations

import argparse
import asyncio
import socket
import sys

import uvicorn

from codefactory.contracts.machines import MAX_MESSAGE_BYTES
from codefactory.core import CodeFactoryError, Settings, configure_logging, get_logger
from codefactory.core.servers import limited_http
from codefactory.core.websockets import LimitedServerWebSocket
from codefactory.modelproxy.server import parse_bind
from codefactory.worker.machines.app import Gateway
from codefactory.worker.machines.composition import build_gateway
from codefactory.worker.machines.deps import SHUTDOWN_WAIT_S

log = get_logger("codefactory.worker.machines")


class _Server(uvicorn.Server):
    """Tells every machine it is a planned restart before uvicorn closes their connections: their tasks go back to
    the queue without the start counting against them."""

    def __init__(self, config: uvicorn.Config, gateway: Gateway) -> None:
        super().__init__(config)
        self._gateway = gateway

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        for server in self.servers:  # first: a machine that is told connects again within a second
            server.close()
        await self._gateway.hub.close_all()
        await super().shutdown(sockets)


async def _main() -> int:
    settings = Settings()
    configure_logging(settings)
    host, port = parse_bind(settings.machine_bind)
    async with build_gateway(settings) as gateway:
        heartbeat = settings.machine_heartbeat_s
        config = uvicorn.Config(
            gateway.app,
            host=host,
            port=port,
            http=limited_http(),
            ws=LimitedServerWebSocket,
            ws_max_size=MAX_MESSAGE_BYTES,
            ws_per_message_deflate=False,  # a machine sends none; a small message could unpack to a large one
            ws_ping_interval=heartbeat,
            ws_ping_timeout=heartbeat * 2,
            proxy_headers=False,
            server_header=False,
            log_config=None,
            lifespan="on",
            timeout_graceful_shutdown=int(SHUTDOWN_WAIT_S) + 15,
        )
        log.info("machine_gateway_listening", host=host, port=port, public_url=settings.machine_public_url)
        await _Server(config, gateway).serve()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m codefactory.worker.machines", description=__doc__)
    parser.parse_args(argv)
    try:
        return asyncio.run(_main())
    except CodeFactoryError as error:
        print(f"error: {error.message}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
