"""Ctrl-C handling for long commands (brief §4.7).

1st press: set the cancel event. The runner stops the agent, cleans up and returns a ``cancelled`` result.
2nd press: stop waiting. Cancel the work, give its own clean-up and a fallback clean-up (destroy the task's
           sandboxes by label) a short grace period, then return so the command exits with 130.
3rd press: exit the process immediately. Print how to remove anything left behind.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
from collections.abc import Awaitable, Callable, Generator
from dataclasses import dataclass

from codefactory.cli.output import Output
from codefactory.core import get_logger

EXIT_INTERRUPTED = 130
FORCE_CLEANUP_GRACE_S = 15.0

log = get_logger("codefactory.cli.interrupts")


@dataclass(frozen=True, slots=True)
class Supervised[T]:
    result: T | None
    """The work's result; None when it was abandoned by a second Ctrl-C."""
    presses: int
    """How many times Ctrl-C was pressed."""

    @property
    def interrupted(self) -> bool:
        return self.presses > 0


class _Presses:
    def __init__(
        self, out: Output, cancel: asyncio.Event, abandon: asyncio.Event, hard_exit: Callable[[int], None]
    ) -> None:
        self.count = 0
        self._out, self._cancel, self._abandon, self._hard_exit = out, cancel, abandon, hard_exit

    def press(self) -> None:
        self.count += 1
        if self.count == 1:
            self._out.notice("Stopping… cleaning up. Press Ctrl-C again to exit now.")
            self._cancel.set()
        elif self.count == 2:
            self._out.notice("Exiting now; still trying to remove the sandbox…")
            self._abandon.set()
        else:
            self._out.notice("Forced exit. Check for leftovers with `cf sandbox ls`; remove them with `cf sandbox rm`.")
            self._hard_exit(EXIT_INTERRUPTED)


@contextlib.contextmanager
def _sigint_handler(loop: asyncio.AbstractEventLoop, handler: Callable[[], None]) -> Generator[None]:
    try:
        loop.add_signal_handler(signal.SIGINT, handler)
    except (NotImplementedError, RuntimeError):  # e.g. Windows, or not the main thread
        previous = signal.signal(signal.SIGINT, lambda _sig, _frame: loop.call_soon_threadsafe(handler))
        try:
            yield
        finally:
            signal.signal(signal.SIGINT, previous)
        return
    try:
        yield
    finally:
        loop.remove_signal_handler(signal.SIGINT)


@dataclass(frozen=True, slots=True)
class InterruptOptions:
    """How ``supervise`` reacts to Ctrl-C. The defaults are for real use; tests change them."""

    install_signal_handler: bool = True
    hard_exit: Callable[[int], None] = os._exit
    grace_s: float = FORCE_CLEANUP_GRACE_S
    presses_hook: Callable[[Callable[[], None]], None] | None = None
    """Receives the press function, so tests can simulate Ctrl-C without signals."""


async def supervise[T](
    work: Callable[[asyncio.Event], Awaitable[T]],
    *,
    cleanup: Callable[[], Awaitable[None]],
    out: Output,
    options: InterruptOptions | None = None,
) -> Supervised[T]:
    """Run ``work(cancel_event)`` with the Ctrl-C behaviour described in the module docstring.

    ``cleanup`` is the fallback for a second press: destroy whatever the work created, found independently of it.
    """
    opts = options or InterruptOptions()
    loop = asyncio.get_running_loop()
    cancel, abandon = asyncio.Event(), asyncio.Event()
    presses = _Presses(out, cancel, abandon, opts.hard_exit)
    if opts.presses_hook is not None:
        opts.presses_hook(presses.press)

    task: asyncio.Task[T] = asyncio.ensure_future(work(cancel))
    abandoned = asyncio.ensure_future(abandon.wait())
    handler = _sigint_handler(loop, presses.press) if opts.install_signal_handler else contextlib.nullcontext()
    with handler:
        try:
            await asyncio.wait({task, abandoned}, return_when=asyncio.FIRST_COMPLETED)
            if task.done():
                return Supervised(task.result(), presses.count)
            task.cancel()
            await _force_cleanup(task, cleanup, opts.grace_s)
            return Supervised(None, presses.count)
        finally:
            abandoned.cancel()


async def _force_cleanup[T](task: asyncio.Task[T], cleanup: Callable[[], Awaitable[None]], grace_s: float) -> None:
    async def fallback() -> None:
        try:
            await cleanup()
        except Exception as error:  # clean-up is best effort; report and go on exiting
            log.warning("fallback clean-up failed", error=str(error))

    done, pending = await asyncio.wait({task, asyncio.ensure_future(fallback())}, timeout=grace_s)
    for future in done:
        if future is task and not task.cancelled() and task.exception() is not None:
            log.warning("work failed while being abandoned", error=str(task.exception()))
    if pending:
        log.warning("clean-up did not finish in time", grace_s=grace_s)
        for future in pending:
            future.cancel()
