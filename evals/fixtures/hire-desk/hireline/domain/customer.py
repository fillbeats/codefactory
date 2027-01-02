from __future__ import annotations

from dataclasses import dataclass

TIERS = ("standard", "trade", "partner")


@dataclass(frozen=True)
class Customer:
    id: str
    name: str
    email: str
    tier: str = "standard"
