"""Cancel a booking and charge for short notice."""

from __future__ import annotations

from datetime import date

from hireline.core.clock import Clock
from hireline.core.errors import StateError
from hireline.core.events import EventBus
from hireline.core.money import percent_of
from hireline.domain.booking import CANCELLED, CONFIRMED, Booking
from hireline.domain.invoice import Invoice, InvoiceLine
from hireline.services.invoicing import InvoicingService
from hireline.services.tables import CANCELLATION_LATE_BP, CANCELLATION_SCALE
from hireline.storage.repositories import Repositories


def fee_share(booking: Booking, cancelled_on: date) -> int:
    notice = (booking.start - cancelled_on).days
    for minimum, basis_points in CANCELLATION_SCALE:
        if notice >= minimum:
            return basis_points
    return CANCELLATION_LATE_BP


class CancellationService:
    def __init__(self, repos: Repositories, invoicing: InvoicingService, clock: Clock, events: EventBus) -> None:
        self.repos = repos
        self.invoicing = invoicing
        self.clock = clock
        self.events = events

    def cancel(self, booking_id: str) -> Invoice:
        booking = self.repos.bookings.get(booking_id)
        if booking.status != CONFIRMED:
            raise StateError(f"a {booking.status} booking cannot be cancelled")
        share = fee_share(booking, self.clock.today())
        booking.status = CANCELLED
        booking.cancelled_at = self.clock.now()
        self.repos.bookings.save(booking)

        hire = sum(line.amount_cents for line in self.invoicing.hire_lines(booking))
        fee = percent_of(hire, share)
        lines = [InvoiceLine("cancellation", "cancellation", "Cancellation fee", fee)] if fee else []
        depot = self.repos.depots.get(booking.depot)
        invoice = self.invoicing.issue(booking, depot.local_date(booking.cancelled_at), lines)
        self.events.publish("booking.cancelled", booking=booking, invoice=invoice)
        return invoice
