from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date


@dataclass
class InvoiceLine:
    kind: str  # hire | delivery | late | damage | cancellation
    category: str  # what the revenue report groups by
    description: str
    amount_cents: int


@dataclass
class Invoice:
    id: str
    booking: str
    depot: str
    issued_on: date
    lines: list[InvoiceLine] = field(default_factory=list)
    tax_cents: int = 0
    deposit_cents: int = 0

    @property
    def total_cents(self) -> int:
        return sum(line.amount_cents for line in self.lines) + self.tax_cents

    @property
    def balance_cents(self) -> int:
        """What the customer still owes; negative means a refund of deposit."""
        return self.total_cents - self.deposit_cents
