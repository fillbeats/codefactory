from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")


def to_cents(amount: Decimal) -> Decimal:
    """Round to two decimals, halves away from zero."""
    return amount.quantize(CENT, rounding=ROUND_HALF_UP)


def format_money(amount: Decimal) -> str:
    """Format with thousands separators and two decimals: 1234.5 -> '1,234.50', -3 -> '-3.00'."""
    return f"{to_cents(amount):,.2f}"
