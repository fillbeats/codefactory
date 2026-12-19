from collections.abc import Iterable
from datetime import date

from ledger.model import Transaction


def filter_transactions(
    transactions: Iterable[Transaction],
    start: date | None = None,
    end: date | None = None,
    category: str | None = None,
) -> list[Transaction]:
    """Transactions from start to end (both inclusive), optionally in one category (case-insensitive)."""
    result = []
    for transaction in transactions:
        if start is not None and transaction.date < start:
            continue
        if end is not None and transaction.date >= end:
            continue
        if category is not None and transaction.category.lower() != category.lower():
            continue
        result.append(transaction)
    return result
