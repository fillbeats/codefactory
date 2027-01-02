"""Change a booking after it is confirmed."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date

from hireline.core.errors import StateError, ValidationError
from hireline.core.events import EventBus
from hireline.core.money import percent_of
from hireline.domain.booking import ACTIVE, Booking
from hireline.services.availability import AvailabilityService
from hireline.services.tables import LONG_HIRE_DISCOUNTS, TIER_DISCOUNTS
from hireline.storage.repositories import Repositories


@dataclass
class Extension:
    booking: Booking
    additional_cents: int


class AmendmentService:
    def __init__(self, repos: Repositories, availability: AvailabilityService, events: EventBus) -> None:
        self.repos = repos
        self.availability = availability
        self.events = events

    def _price(self, booking: Booking) -> int:
        """The total for hire and delivery, with tax."""
        days = (booking.end - booking.start).days
        discount_bp = TIER_DISCOUNTS[booking.tier]
        for threshold, basis_points in LONG_HIRE_DISCOUNTS:
            if days >= threshold and basis_points > discount_bp:
                discount_bp = basis_points
        subtotal = booking.delivery_cents
        for line in booking.lines:
            weeks, rest = days // 7, days % 7
            gross = line.quantity * (weeks * line.week_cents + min(line.week_cents, rest * line.day_cents))
            subtotal += gross - percent_of(gross, discount_bp)
        return subtotal + percent_of(subtotal, booking.tax_bp)

    def extend(self, booking_id: str, new_end: date) -> Extension:
        booking = self.repos.bookings.get(booking_id)
        if booking.status not in ACTIVE:
            raise StateError(f"a {booking.status} booking cannot be extended")
        if new_end <= booking.end:
            raise ValidationError("end must be later than the current end")
        longer = replace(booking, end=new_end)
        depot = self.repos.depots.get(booking.depot)
        wanted: dict[str, int] = {}
        for line in booking.lines:
            wanted[line.sku] = wanted.get(line.sku, 0) + line.quantity
        self.availability.require(depot, wanted, longer.period, ignore=booking.id)
        additional = self._price(longer) - self._price(booking)
        self.repos.bookings.save(longer)
        self.events.publish("booking.extended", booking=longer)
        return Extension(longer, additional)
