"""Rates that are policy rather than catalogue data. All in basis points."""

TIER_DISCOUNTS = {"standard": 0, "trade": 1000, "partner": 1500}

# (minimum days, discount)
LONG_HIRE_DISCOUNTS = ((14, 500), (28, 1200))

LATE_FEE_BP = 15000

# (minimum days of notice, share of the discounted hire charged)
CANCELLATION_SCALE = ((7, 0), (2, 2500))
CANCELLATION_LATE_BP = 5000
