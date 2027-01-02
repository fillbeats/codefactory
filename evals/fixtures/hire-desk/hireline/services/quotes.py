"""Price a hire at today's rates without booking it."""

from __future__ import annotations

from dataclasses import dataclass

from hireline.core.dates import Period
from hireline.core.money import percent_of
from hireline.services.tables import LONG_HIRE_DISCOUNTS, TIER_DISCOUNTS
from hireline.storage.repositories import Repositories


@dataclass
class QuoteLine:
    sku: str
    quantity: int
    gross_cents: int
    discount_cents: int

    @property
    def net_cents(self) -> int:
        return self.gross_cents - self.discount_cents


@dataclass
class Quote:
    lines: list[QuoteLine]
    delivery_cents: int
    tax_cents: int
    deposit_cents: int

    @property
    def total_cents(self) -> int:
        return sum(line.net_cents for line in self.lines) + self.delivery_cents + self.tax_cents


class QuoteService:
    def __init__(self, repos: Repositories) -> None:
        self.repos = repos

    def quote(
        self, depot_id: str, customer_id: str, period: Period, items: dict[str, int], *, delivery: bool
    ) -> Quote:
        depot = self.repos.depots.get(depot_id)
        customer = self.repos.customers.get(customer_id)
        long_bp = 0
        for threshold, basis_points in LONG_HIRE_DISCOUNTS:
            if period.days >= threshold:
                long_bp = max(long_bp, basis_points)
        discount_bp = max(TIER_DISCOUNTS[customer.tier], long_bp)

        lines = []
        deposit = 0
        for sku_id, quantity in items.items():
            sku = self.repos.skus.get(sku_id)
            weeks, rest = divmod(period.days, 7)
            unit = weeks * sku.week_cents + min(rest * sku.day_cents, sku.week_cents)
            gross = unit * quantity
            lines.append(QuoteLine(sku_id, quantity, gross, percent_of(gross, discount_bp)))
            deposit += sku.deposit_cents * quantity

        delivery_cents = depot.delivery_cents if delivery else 0
        taxable = sum(line.net_cents for line in lines) + delivery_cents
        return Quote(lines, delivery_cents, percent_of(taxable, depot.tax_bp), deposit)
