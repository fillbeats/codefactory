"""``python -m codefactory.worker``: run a worker until SIGTERM or Ctrl-C.

--once        run claimable jobs one by one, then exit (cron-style, tests)
--worker-id   name in leases and sandbox labels (default: CF_WORKER_ID or <host>-<pid>)
"""

from __future__ import annotations

import argparse
import asyncio
import signal
import sys

from codefactory.core import CodeFactoryError, Settings, configure_logging, get_logger
from codefactory.worker.composition import build_worker

log = get_logger("codefactory.worker")


async def _main(once: bool, worker_id: str | None) -> int:
    settings = Settings()
    configure_logging(settings)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    async with build_worker(settings, worker_id=worker_id) as runtime:
        if once:
            await runtime.reaper.sweep()
            count = await runtime.worker.drain()
            log.info("worker_drained", jobs=count)
            return 0
        reaper = asyncio.create_task(runtime.reaper.run_forever(stop))
        try:
            await runtime.worker.run_forever(stop)
        finally:
            stop.set()
            await reaper
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m codefactory.worker", description=__doc__)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--worker-id", default=None)
    args = parser.parse_args(argv)
    try:
        return asyncio.run(_main(args.once, args.worker_id))
    except CodeFactoryError as error:
        print(f"error: {error.message}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
