"""Take gear back and invoice the hire."""

from __future__ import annotations

from hireline.core.clock import Clock
from hireline.core.errors import StateError, ValidationError
from hireline.core.events import EventBus
from hireline.core.money import percent_of
from hireline.domain.booking import OUT, RETURNED, Booking
from hireline.domain.invoice import Invoice, InvoiceLine
from hireline.services.invoicing import InvoicingService
from hireline.services.tables import LATE_FEE_BP
from hireline.storage.repositories import Repositories


class ReturnService:
    def __init__(self, repos: Repositories, invoicing: InvoicingService, clock: Clock, events: EventBus) -> None:
        self.repos = repos
        self.invoicing = invoicing
        self.clock = clock
        self.events = events

    def receive(self, booking_id: str, damage: list[tuple[str, int]]) -> Invoice:
        booking = self.repos.bookings.get(booking_id)
        if booking.status != OUT:
            raise StateError(f"a {booking.status} booking cannot be returned")
        for sku_id, _ in damage:
            if not booking.quantity_of(sku_id):
                raise ValidationError(f"{sku_id!r} is not part of this booking")
        booking.status = RETURNED
        booking.returned_at = self.clock.now()
        self.repos.bookings.save(booking)

        lines, tax = self.invoicing.charges(booking)
        lines += self._late_lines(booking)
        lines += self._damage_lines(damage)
        invoice = self.invoicing.issue(
            booking, self.clock.today(), lines, tax_cents=tax, deposit_cents=booking.deposit_cents
        )
        self.events.publish("booking.returned", booking=booking, invoice=invoice)
        return invoice

    def _late_lines(self, booking: Booking) -> list[InvoiceLine]:
        assert booking.returned_at is not None
        days_late = (booking.returned_at.date() - booking.end).days
        if days_late <= 0:
            return []
        lines = []
        for line in booking.lines:
            sku = self.repos.skus.get(line.sku)
            fee = percent_of(line.day_cents * line.quantity, LATE_FEE_BP) * days_late
            lines.append(InvoiceLine("late", sku.category, f"{sku.name}: {days_late} days late", fee))
        return lines

    def _damage_lines(self, damage: list[tuple[str, int]]) -> list[InvoiceLine]:
        lines = []
        for sku_id, cents in damage:
            sku = self.repos.skus.get(sku_id)
            lines.append(InvoiceLine("damage", sku.category, f"Damage to {sku.name}", cents))
        return lines
