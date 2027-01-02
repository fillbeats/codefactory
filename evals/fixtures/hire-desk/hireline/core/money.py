"""Money as integer cents."""

from __future__ import annotations

import re

from hireline.core.errors import ValidationError

_AMOUNT = re.compile(r"^(\d{1,9})(?:\.(\d{1,2}))?$")


def parse(text: object, field: str = "amount") -> int:
    """`"12.5"` -> 1250. Only plain non-negative decimals."""
    match = _AMOUNT.match(text) if isinstance(text, str) else None
    if not match:
        raise ValidationError(f"{field} must be an amount such as \"12.50\"")
    whole, cents = match.group(1), (match.group(2) or "").ljust(2, "0")
    return int(whole) * 100 + int(cents)


def show(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    whole, part = divmod(abs(cents), 100)
    return f"{sign}{whole}.{part:02d}"


def percent_of(cents: int, basis_points: int) -> int:
    """`basis_points` hundredths of a percent of a non-negative amount, rounded half up."""
    return (cents * basis_points + 5000) // 10000
