from dataclasses import dataclass
from datetime import date
from decimal import Decimal


@dataclass(frozen=True)
class Transaction:
    """One line of a statement. Income is positive, spending negative."""

    date: date
    description: str
    category: str
    amount: Decimal
