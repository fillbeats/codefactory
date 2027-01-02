"""Check request bodies before they reach a service."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from hireline.core import money
from hireline.core.dates import Period, parse_date
from hireline.core.errors import ValidationError

MAX_DAYS = 180


@dataclass(frozen=True)
class HireRequest:
    depot: str
    customer: str
    period: Period
    items: dict[str, int]
    delivery: bool


def require_object(body: Any, allowed: set[str]) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise ValidationError("the body must be a JSON object")
    if unknown := sorted(set(body) - allowed):
        raise ValidationError(f"unknown field(s): {', '.join(unknown)}")
    return body


def text(body: dict[str, Any], name: str) -> str:
    value = body.get(name)
    if not isinstance(value, str) or not value:
        raise ValidationError(f"{name} is required")
    return value


def positive_int(value: Any, name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValidationError(f"{name} must be a positive whole number")
    return value


def flag(body: dict[str, Any], name: str) -> bool:
    value = body.get(name, False)
    if not isinstance(value, bool):
        raise ValidationError(f"{name} must be true or false")
    return value


def hire_request(body: Any) -> HireRequest:
    body = require_object(body, {"depot", "customer", "start", "days", "items", "delivery"})
    start = parse_date(body.get("start"), "start")
    days = positive_int(body.get("days"), "days")
    if days > MAX_DAYS:
        raise ValidationError(f"days must be at most {MAX_DAYS}")
    entries = body.get("items")
    if not isinstance(entries, list) or not entries:
        raise ValidationError("items must be a non-empty list")
    items: dict[str, int] = {}
    for entry in entries:
        entry = require_object(entry, {"sku", "quantity"})
        sku = text(entry, "sku")
        items[sku] = items.get(sku, 0) + positive_int(entry.get("quantity"), "quantity")
    return HireRequest(
        depot=text(body, "depot"),
        customer=text(body, "customer"),
        period=Period(start, start + timedelta(days=days)),
        items=items,
        delivery=flag(body, "delivery"),
    )


def damage_report(body: Any) -> list[tuple[str, int]]:
    body = require_object(body or {}, {"damage"})
    entries = body.get("damage", [])
    if not isinstance(entries, list):
        raise ValidationError("damage must be a list")
    result = []
    for entry in entries:
        entry = require_object(entry, {"sku", "amount"})
        result.append((text(entry, "sku"), money.parse(entry.get("amount"))))
    return result
