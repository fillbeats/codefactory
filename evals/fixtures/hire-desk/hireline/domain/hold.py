from __future__ import annotations

from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class MaintenanceHold:
    """Units taken out of service from `first_day` to `last_day`, both included."""

    id: str
    depot: str
    sku: str
    quantity: int
    first_day: date
    last_day: date
    reason: str = ""

    def covers(self, day: date) -> bool:
        return self.first_day <= day <= self.last_day
