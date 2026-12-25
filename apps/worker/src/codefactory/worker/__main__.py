"""``python -m codefactory.worker``: run a worker until SIGTERM or Ctrl-C.

The first SIGTERM or Ctrl-C finishes: no new task starts, the running ones end as they would (at most
CF_WORKER_FINISH_S), then the worker exits; nothing goes back to the queue. A second one stops at once: running tasks
are put back in the queue and start again on another worker.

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
    finish = asyncio.Event()
    loop = asyncio.get_running_loop()

    def on_signal() -> None:
        if finish.is_set():
            log.warning("worker_stopping_now", note="running tasks go back to the queue")
            stop.set()
            return
        finish.set()
        log.warning(
            "worker_finishing_requested",
            note="no new tasks; running ones finish first. Send the signal again to stop now.",
            at_most_s=settings.worker_finish_s,
        )
        loop.call_later(settings.worker_finish_s, stop.set)

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, on_signal)
    async with build_worker(settings, worker_id=worker_id) as runtime:
        if once:
            await runtime.reaper.sweep()
            count = await runtime.worker.drain()
            log.info("worker_drained", jobs=count)
            return 0
        reaper = asyncio.create_task(runtime.reaper.run_forever(stop))
        try:
            await runtime.worker.run_forever(stop, finish)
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
