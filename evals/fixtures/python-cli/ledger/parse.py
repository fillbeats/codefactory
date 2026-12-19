import csv
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from ledger.model import Transaction

REQUIRED_COLUMNS = ("date", "description", "category", "amount")


class ParseError(ValueError):
    """The statement could not be read. The message says where and why."""


def parse_amount(text: str) -> Decimal:
    cleaned = text.strip().replace("$", "").replace(",", "")
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        raise ParseError(f"not an amount: {text!r}") from None


def parse_date(text: str) -> date:
    try:
        return date.fromisoformat(text.strip())
    except ValueError:
        raise ParseError(f"not a date (expected YYYY-MM-DD): {text!r}") from None


def read_transactions(path: str | Path) -> list[Transaction]:
    """Read a statement CSV. Raises ParseError with the line number on bad input."""
    with open(path, newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        missing = [c for c in REQUIRED_COLUMNS if c not in (reader.fieldnames or [])]
        if missing:
            raise ParseError(f"missing column(s): {', '.join(missing)}")
        transactions = []
        for line_number, row in enumerate(reader, start=2):
            try:
                transactions.append(
                    Transaction(
                        date=parse_date(row["date"]),
                        description=row["description"].strip(),
                        category=row["category"].strip() or "uncategorized",
                        amount=parse_amount(row["amount"]),
                    )
                )
            except ParseError as error:
                raise ParseError(f"line {line_number}: {error}") from None
        return transactions
