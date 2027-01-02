"""Records to documents and back. Every stored field is listed here."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from hireline.domain.booking import Booking, BookingLine
from hireline.domain.catalog import Sku
from hireline.domain.customer import Customer
from hireline.domain.depot import Depot
from hireline.domain.hold import MaintenanceHold
from hireline.domain.invoice import Invoice, InvoiceLine

Document = dict[str, Any]


def _instant(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _read_instant(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


def encode_depot(depot: Depot) -> Document:
    return {
        "id": depot.id,
        "name": depot.name,
        "utc_offset_minutes": depot.utc_offset_minutes,
        "tax_bp": depot.tax_bp,
        "delivery_cents": depot.delivery_cents,
        "turnaround_days": depot.turnaround_days,
        "closed_weekdays": list(depot.closed_weekdays),
        "holidays": [day.isoformat() for day in depot.holidays],
    }


def decode_depot(doc: Document) -> Depot:
    return Depot(
        id=doc["id"],
        name=doc["name"],
        utc_offset_minutes=doc["utc_offset_minutes"],
        tax_bp=doc["tax_bp"],
        delivery_cents=doc["delivery_cents"],
        turnaround_days=doc["turnaround_days"],
        closed_weekdays=tuple(doc["closed_weekdays"]),
        holidays=tuple(date.fromisoformat(day) for day in doc["holidays"]),
    )


def encode_sku(sku: Sku) -> Document:
    return {
        "id": sku.id,
        "name": sku.name,
        "category": sku.category,
        "day_cents": sku.day_cents,
        "week_cents": sku.week_cents,
        "deposit_cents": sku.deposit_cents,
        "fleet": dict(sku.fleet),
    }


def decode_sku(doc: Document) -> Sku:
    return Sku(**doc)


def encode_customer(customer: Customer) -> Document:
    return {"id": customer.id, "name": customer.name, "email": customer.email, "tier": customer.tier}


def decode_customer(doc: Document) -> Customer:
    return Customer(**doc)


def encode_booking(booking: Booking) -> Document:
    return {
        "id": booking.id,
        "depot": booking.depot,
        "customer": booking.customer,
        "start": booking.start.isoformat(),
        "end": booking.end.isoformat(),
        "tier": booking.tier,
        "tax_bp": booking.tax_bp,
        "delivery_cents": booking.delivery_cents,
        "lines": [
            {
                "sku": line.sku,
                "quantity": line.quantity,
                "day_cents": line.day_cents,
                "week_cents": line.week_cents,
                "deposit_cents": line.deposit_cents,
            }
            for line in booking.lines
        ],
        "status": booking.status,
        "created_at": _instant(booking.created_at),
        "checked_out_at": _instant(booking.checked_out_at),
        "returned_at": _instant(booking.returned_at),
        "cancelled_at": _instant(booking.cancelled_at),
    }


def decode_booking(doc: Document) -> Booking:
    return Booking(
        id=doc["id"],
        depot=doc["depot"],
        customer=doc["customer"],
        start=date.fromisoformat(doc["start"]),
        end=date.fromisoformat(doc["end"]),
        tier=doc["tier"],
        tax_bp=doc["tax_bp"],
        delivery_cents=doc["delivery_cents"],
        lines=[BookingLine(**line) for line in doc["lines"]],
        status=doc["status"],
        created_at=_read_instant(doc["created_at"]),
        checked_out_at=_read_instant(doc["checked_out_at"]),
        returned_at=_read_instant(doc["returned_at"]),
        cancelled_at=_read_instant(doc["cancelled_at"]),
    )


def encode_invoice(invoice: Invoice) -> Document:
    return {
        "id": invoice.id,
        "booking": invoice.booking,
        "depot": invoice.depot,
        "issued_on": invoice.issued_on.isoformat(),
        "lines": [
            {
                "kind": line.kind,
                "category": line.category,
                "description": line.description,
                "amount_cents": line.amount_cents,
            }
            for line in invoice.lines
        ],
        "tax_cents": invoice.tax_cents,
        "deposit_cents": invoice.deposit_cents,
    }


def decode_invoice(doc: Document) -> Invoice:
    return Invoice(
        id=doc["id"],
        booking=doc["booking"],
        depot=doc["depot"],
        issued_on=date.fromisoformat(doc["issued_on"]),
        lines=[InvoiceLine(**line) for line in doc["lines"]],
        tax_cents=doc["tax_cents"],
        deposit_cents=doc["deposit_cents"],
    )


def encode_hold(hold: MaintenanceHold) -> Document:
    return {
        "id": hold.id,
        "depot": hold.depot,
        "sku": hold.sku,
        "quantity": hold.quantity,
        "first_day": hold.first_day.isoformat(),
        "last_day": hold.last_day.isoformat(),
        "reason": hold.reason,
    }


def decode_hold(doc: Document) -> MaintenanceHold:
    return MaintenanceHold(
        **{**doc, "first_day": date.fromisoformat(doc["first_day"]), "last_day": date.fromisoformat(doc["last_day"])}
    )
