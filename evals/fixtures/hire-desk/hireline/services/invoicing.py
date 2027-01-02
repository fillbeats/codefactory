"""Turn a booking into invoice lines, at the rates it was confirmed with."""

from __future__ import annotations

from datetime import date

from hireline.core.money import percent_of
from hireline.domain.booking import Booking
from hireline.domain.invoice import Invoice, InvoiceLine
from hireline.services.tables import LONG_HIRE_DISCOUNTS, TIER_DISCOUNTS
from hireline.storage.repositories import Repositories


class InvoicingService:
    def __init__(self, repos: Repositories) -> None:
        self.repos = repos

    def hire_lines(self, booking: Booking) -> list[InvoiceLine]:
        days = booking.period.days
        long_bp = max((bp for threshold, bp in LONG_HIRE_DISCOUNTS if days >= threshold), default=0)
        discount_bp = max(long_bp, TIER_DISCOUNTS[booking.tier])
        result = []
        for line in booking.lines:
            sku = self.repos.skus.get(line.sku)
            full_weeks = days // 7
            spare_cost = (days % 7) * line.day_cents
            if spare_cost > line.week_cents:
                spare_cost = line.week_cents
            gross = (full_weeks * line.week_cents + spare_cost) * line.quantity
            net = gross - percent_of(gross, discount_bp)
            result.append(InvoiceLine("hire", sku.category, f"{line.quantity} x {sku.name}, {days} days", net))
        return result

    def charges(self, booking: Booking) -> tuple[list[InvoiceLine], int]:
        """Hire and delivery lines, and the tax on them."""
        lines = self.hire_lines(booking)
        if booking.delivery_cents:
            lines.append(InvoiceLine("delivery", "delivery", "Delivery", booking.delivery_cents))
        tax = percent_of(sum(line.amount_cents for line in lines), booking.tax_bp)
        return lines, tax

    def issue(
        self,
        booking: Booking,
        issued_on: date,
        lines: list[InvoiceLine],
        *,
        tax_cents: int = 0,
        deposit_cents: int = 0,
    ) -> Invoice:
        invoice = Invoice(
            id=self.repos.store.next_id("inv"),
            booking=booking.id,
            depot=booking.depot,
            issued_on=issued_on,
            lines=lines,
            tax_cents=tax_cents,
            deposit_cents=deposit_cents,
        )
        return self.repos.invoices.save(invoice)
