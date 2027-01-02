"""What can be hired."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Sku:
    id: str
    name: str
    category: str
    day_cents: int
    week_cents: int
    deposit_cents: int
    fleet: dict[str, int]  # depot id -> units owned there

    def units_at(self, depot_id: str) -> int:
        return self.fleet.get(depot_id, 0)
