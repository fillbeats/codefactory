from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest

from codefactory.cli.interrupts import EXIT_INTERRUPTED, InterruptOptions, supervise
from codefactory.cli.testing import Captured


class Presser:
    def __init__(self) -> None:
        self.press: Callable[[], None] = lambda: None

    def hook(self, press: Callable[[], None]) -> None:
        self.press = press


def options(presser: Presser, exits: list[int] | None = None, grace_s: float = 2.0) -> InterruptOptions:
    return InterruptOptions(
        install_signal_handler=False,
        presses_hook=presser.hook,
        hard_exit=(exits.append if exits is not None else lambda _code: None),
        grace_s=grace_s,
    )


async def test_no_interrupt_returns_the_result(captured: Captured) -> None:
    async def work(cancel: asyncio.Event) -> str:
        return "done"

    async def cleanup() -> None:
        raise AssertionError("cleanup must not run")

    supervised = await supervise(work, cleanup=cleanup, out=captured.output, options=options(Presser()))
    assert (supervised.result, supervised.presses, supervised.interrupted) == ("done", 0, False)


async def test_first_press_sets_cancel_and_waits_for_the_work(captured: Captured) -> None:
    presser = Presser()

    async def work(cancel: asyncio.Event) -> str:
        asyncio.get_running_loop().call_soon(presser.press)
        await cancel.wait()
        await asyncio.sleep(0.01)  # the runner's own clean-up
        return "cancelled cleanly"

    async def cleanup() -> None:
        raise AssertionError("cleanup must not run on the first press")

    supervised = await supervise(work, cleanup=cleanup, out=captured.output, options=options(presser))
    assert (supervised.result, supervised.presses) == ("cancelled cleanly", 1)
    assert "Stopping" in captured.err


async def test_second_press_abandons_the_work_and_runs_the_fallback(captured: Captured) -> None:
    presser = Presser()
    cleaned: list[str] = []
    work_cancelled = asyncio.Event()

    async def work(cancel: asyncio.Event) -> str:
        loop = asyncio.get_running_loop()
        loop.call_soon(presser.press)
        loop.call_later(0.02, presser.press)
        try:
            await asyncio.Event().wait()  # ignores the cancel event
        except asyncio.CancelledError:
            work_cancelled.set()
            raise
        return "never"

    async def cleanup() -> None:
        cleaned.append("fallback")

    supervised = await asyncio.wait_for(
        supervise(work, cleanup=cleanup, out=captured.output, options=options(presser)), timeout=2
    )
    assert (supervised.result, supervised.presses) == (None, 2)
    assert cleaned == ["fallback"]
    assert work_cancelled.is_set()
    assert "Exiting now" in captured.err


async def test_slow_cleanup_is_bounded_by_the_grace_period(captured: Captured) -> None:
    presser = Presser()

    async def work(cancel: asyncio.Event) -> str:
        asyncio.get_running_loop().call_soon(presser.press)
        asyncio.get_running_loop().call_soon(presser.press)
        await asyncio.Event().wait()
        return "never"

    async def cleanup() -> None:
        await asyncio.sleep(30)

    supervised = await asyncio.wait_for(
        supervise(work, cleanup=cleanup, out=captured.output, options=options(presser, grace_s=0.05)), timeout=2
    )
    assert supervised.result is None


async def test_failing_cleanup_does_not_stop_the_exit(captured: Captured) -> None:
    presser = Presser()

    async def work(cancel: asyncio.Event) -> str:
        asyncio.get_running_loop().call_soon(presser.press)
        asyncio.get_running_loop().call_soon(presser.press)
        await asyncio.Event().wait()
        return "never"

    async def cleanup() -> None:
        raise RuntimeError("docker went away")

    supervised = await supervise(work, cleanup=cleanup, out=captured.output, options=options(presser))
    assert supervised.result is None


async def test_third_press_exits_hard(captured: Captured) -> None:
    presser = Presser()
    exits: list[int] = []

    async def work(cancel: asyncio.Event) -> str:
        await asyncio.sleep(0)
        for _ in range(3):
            presser.press()
        return "x"

    async def cleanup() -> None:
        return None

    await supervise(work, cleanup=cleanup, out=captured.output, options=options(presser, exits))
    assert exits == [EXIT_INTERRUPTED]
    assert "cf sandbox ls" in captured.err


async def test_work_exception_propagates(captured: Captured) -> None:
    async def work(cancel: asyncio.Event) -> str:
        raise ValueError("boom")

    async def cleanup() -> None:
        return None

    with pytest.raises(ValueError, match="boom"):
        await supervise(work, cleanup=cleanup, out=captured.output, options=options(Presser()))
