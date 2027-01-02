"""Read-only summaries."""

from __future__ import annotations

from hireline.core.clock import Clock
from hireline.domain.booking import OUT, Booking
from hireline.storage.repositories import Repositories


class ReportService:
    def __init__(self, repos: Repositories, clock: Clock) -> None:
        self.repos = repos
        self.clock = clock

    def revenue(self, year: int, month: int) -> dict[str, int]:
        totals: dict[str, int] = {}
        for invoice in self.repos.invoices.all():
            if (invoice.issued_on.year, invoice.issued_on.month) != (year, month):
                continue
            for line in invoice.lines:
                totals[line.category] = totals.get(line.category, 0) + line.amount_cents
        return dict(sorted(totals.items()))

    def overdue(self, depot_id: str) -> list[tuple[Booking, int]]:
        depot = self.repos.depots.get(depot_id)
        today = depot.local_date(self.clock.now())
        late = [
            (booking, (today - booking.end).days)
            for booking in self.repos.bookings.all()
            if booking.depot == depot.id and booking.status == OUT and booking.end < today
        ]
        return sorted(late, key=lambda item: (-item[1], item[0].id))
