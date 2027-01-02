"""Bookings and the states they move through."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

from hireline.core.dates import Period

CONFIRMED = "confirmed"
OUT = "out"
RETURNED = "returned"
CANCELLED = "cancelled"
STATUSES = (CONFIRMED, OUT, RETURNED, CANCELLED)
ACTIVE = (CONFIRMED, OUT)  # these hold stock


@dataclass
class BookingLine:
    sku: str
    quantity: int
    day_cents: int
    week_cents: int
    deposit_cents: int


@dataclass
class Booking:
    id: str
    depot: str
    customer: str
    start: date
    end: date
    tier: str
    tax_bp: int
    delivery_cents: int
    lines: list[BookingLine] = field(default_factory=list)
    status: str = CONFIRMED
    created_at: datetime | None = None
    checked_out_at: datetime | None = None
    returned_at: datetime | None = None
    cancelled_at: datetime | None = None

    @property
    def period(self) -> Period:
        return Period(self.start, self.end)

    @property
    def deposit_cents(self) -> int:
        return sum(line.deposit_cents * line.quantity for line in self.lines)

    def quantity_of(self, sku: str) -> int:
        return sum(line.quantity for line in self.lines if line.sku == sku)
