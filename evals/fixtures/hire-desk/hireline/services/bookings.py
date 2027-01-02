"""Create bookings and hand the gear over."""

from __future__ import annotations

from hireline.core.clock import Clock
from hireline.core.dates import Period
from hireline.core.errors import StateError, ValidationError
from hireline.core.events import EventBus
from hireline.domain.booking import CONFIRMED, OUT, Booking, BookingLine
from hireline.services.availability import AvailabilityService
from hireline.storage.repositories import Repositories


class BookingService:
    def __init__(
        self, repos: Repositories, availability: AvailabilityService, clock: Clock, events: EventBus
    ) -> None:
        self.repos = repos
        self.availability = availability
        self.clock = clock
        self.events = events

    def create(
        self, depot_id: str, customer_id: str, period: Period, items: dict[str, int], *, delivery: bool
    ) -> Booking:
        depot = self.repos.depots.get(depot_id)
        customer = self.repos.customers.get(customer_id)
        if period.start < depot.local_date(self.clock.now()):
            raise ValidationError("start is in the past")
        if not depot.is_open(period.start) or not depot.is_open(period.end):
            raise ValidationError("the depot is closed on the pick-up or return day")
        lines = []
        for sku_id, quantity in items.items():
            sku = self.repos.skus.get(sku_id)
            lines.append(BookingLine(sku.id, quantity, sku.day_cents, sku.week_cents, sku.deposit_cents))
        self.availability.require(depot, items, period)
        booking = Booking(
            id=self.repos.store.next_id("bk"),
            depot=depot.id,
            customer=customer.id,
            start=period.start,
            end=period.end,
            tier=customer.tier,
            tax_bp=depot.tax_bp,
            delivery_cents=depot.delivery_cents if delivery else 0,
            lines=lines,
            created_at=self.clock.now(),
        )
        self.repos.bookings.save(booking)
        self.events.publish("booking.confirmed", booking=booking)
        return booking

    def checkout(self, booking_id: str) -> Booking:
        booking = self.repos.bookings.get(booking_id)
        if booking.status != CONFIRMED:
            raise StateError(f"a {booking.status} booking cannot be checked out")
        depot = self.repos.depots.get(booking.depot)
        if depot.local_date(self.clock.now()) < booking.start:
            raise StateError("the hire has not started yet")
        booking.status = OUT
        booking.checked_out_at = self.clock.now()
        return self.repos.bookings.save(booking)
