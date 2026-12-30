from __future__ import annotations

from codefactory.core.websockets import CONTROL_FRAMES, WINDOW_S, FrameLimit, Ledger


def test_frames_are_counted_per_window_and_control_frames_on_their_own() -> None:
    limit = FrameLimit(10)
    start = 1000.0
    limit._since = start  # pyright: ignore[reportPrivateUsage]
    assert all(limit.allow(control=False, now=start) for _ in range(10))
    assert all(limit.allow(control=True, now=start) for _ in range(CONTROL_FRAMES))
    assert limit.allow(control=False, now=start + WINDOW_S)  # a new window
    assert all(limit.allow(control=False, now=start + WINDOW_S) for _ in range(9))
    assert not limit.allow(control=False, now=start + WINDOW_S)
    assert not limit.allow(control=False, now=start + 5 * WINDOW_S)  # over once: the connection is being ended


class Holder:
    def __init__(self, group: str, held: int) -> None:
        self.group, self.held, self.ended = group, held, False

    def held_bytes(self) -> int:
        return self.held

    def end_for_memory(self, held: int) -> None:
        assert held == self.held
        self.ended = True


def test_the_largest_of_the_group_that_holds_the_most_is_ended() -> None:
    ledger = Ledger(100)
    honest = Holder("honest", 30)
    hoarders = [Holder("hoarder", size) for size in (20, 25, 20)]
    for holder in (honest, *hoarders):
        ledger.update(holder)
    assert ledger.total == 95 and not any(h.ended for h in (honest, *hoarders))
    late = Holder("honest", 10)  # one more, and it is too much: not its fault
    ledger.update(late)
    assert [h.ended for h in (honest, late, *hoarders)] == [False, False, False, True, False]
    assert ledger.total == 80


def test_what_was_passed_on_meanwhile_does_not_count_against_anybody() -> None:
    ledger = Ledger(100)
    first, second = Holder("a", 90), Holder("b", 90)
    ledger.update(first)
    first.held = 0  # delivered since
    ledger.update(second)
    assert not first.ended and not second.ended and ledger.total == 90
    ledger.remove(first)
    ledger.remove(second)
    ledger.remove(second)
    assert ledger.total == 0
