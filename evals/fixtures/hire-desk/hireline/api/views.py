"""Records as the JSON the API answers with."""

from __future__ import annotations

from typing import Any

from hireline.core.money import show
from hireline.domain.booking import Booking
from hireline.domain.catalog import Sku
from hireline.domain.depot import Depot
from hireline.domain.invoice import Invoice
from hireline.services.quotes import Quote


def depot_view(depot: Depot) -> dict[str, Any]:
    return {"id": depot.id, "name": depot.name, "utcOffsetMinutes": depot.utc_offset_minutes}


def sku_view(sku: Sku) -> dict[str, Any]:
    return {
        "id": sku.id,
        "name": sku.name,
        "category": sku.category,
        "dayRate": show(sku.day_cents),
        "weekRate": show(sku.week_cents),
        "deposit": show(sku.deposit_cents),
    }


def quote_view(quote: Quote) -> dict[str, Any]:
    return {
        "lines": [
            {
                "sku": line.sku,
                "quantity": line.quantity,
                "gross": show(line.gross_cents),
                "discount": show(line.discount_cents),
                "net": show(line.net_cents),
            }
            for line in quote.lines
        ],
        "delivery": show(quote.delivery_cents),
        "tax": show(quote.tax_cents),
        "total": show(quote.total_cents),
        "deposit": show(quote.deposit_cents),
    }


def booking_view(booking: Booking) -> dict[str, Any]:
    return {
        "id": booking.id,
        "depot": booking.depot,
        "customer": booking.customer,
        "start": booking.start.isoformat(),
        "end": booking.end.isoformat(),
        "status": booking.status,
        "delivery": booking.delivery_cents > 0,
        "items": [{"sku": line.sku, "quantity": line.quantity} for line in booking.lines],
    }


def invoice_view(invoice: Invoice) -> dict[str, Any]:
    return {
        "id": invoice.id,
        "booking": invoice.booking,
        "issuedOn": invoice.issued_on.isoformat(),
        "lines": [
            {"kind": line.kind, "description": line.description, "amount": show(line.amount_cents)}
            for line in invoice.lines
        ],
        "tax": show(invoice.tax_cents),
        "total": show(invoice.total_cents),
        "deposit": show(invoice.deposit_cents),
        "balance": show(invoice.balance_cents),
    }
