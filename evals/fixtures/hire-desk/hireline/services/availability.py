"""How many units are free, day by day."""

from __future__ import annotations

from datetime import date

from hireline.core.dates import Period
from hireline.core.errors import ConflictError
from hireline.domain.booking import ACTIVE
from hireline.domain.depot import Depot
from hireline.storage.repositories import Repositories


class AvailabilityService:
    def __init__(self, repos: Repositories) -> None:
        self.repos = repos

    def committed(self, depot: Depot, sku_id: str, day: date, *, ignore: str | None = None) -> int:
        """Units of a sku that cannot be hired on `day`: booked, being cleaned, or in maintenance."""
        total = 0
        for booking in self.repos.bookings.all():
            if booking.id == ignore or booking.depot != depot.id or booking.status not in ACTIVE:
                continue
            if day in booking.period.padded(depot.turnaround_days):
                total += booking.quantity_of(sku_id)
        for hold in self.repos.holds.all():
            if hold.depot == depot.id and hold.sku == sku_id and hold.covers(day):
                total += hold.quantity
        return total

    def free(self, depot: Depot, sku_id: str, period: Period, *, ignore: str | None = None) -> int:
        """The most units that could be hired for `period`, allowing for their cleaning afterwards."""
        owned = self.repos.skus.get(sku_id).units_at(depot.id)
        window = period.padded(depot.turnaround_days)
        peak = max(self.committed(depot, sku_id, day, ignore=ignore) for day in window)
        return max(owned - peak, 0)

    def require(
        self, depot: Depot, wanted: dict[str, int], period: Period, *, ignore: str | None = None
    ) -> None:
        for sku_id, quantity in wanted.items():
            free = self.free(depot, sku_id, period, ignore=ignore)
            if quantity > free:
                raise ConflictError(f"only {free} of {sku_id!r} free for those dates")
