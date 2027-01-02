"""One function per endpoint: validate, call a service, build the view."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from hireline.api import validation, views
from hireline.api.router import Router
from hireline.core.dates import parse_date, parse_month
from hireline.core.errors import ValidationError
from hireline.core.money import show

if TYPE_CHECKING:
    from hireline.app import Services

Query = dict[str, str]


def register(router: Router, services: Services) -> None:
    repos = services.repos

    def list_depots(query: Query, body: Any) -> tuple[int, Any]:
        return 200, {"items": [views.depot_view(d) for d in repos.depots.all()]}

    def list_skus(query: Query, body: Any) -> tuple[int, Any]:
        return 200, {"items": [views.sku_view(s) for s in repos.skus.all()]}

    def create_quote(query: Query, body: Any) -> tuple[int, Any]:
        request = validation.hire_request(body)
        quote = services.quotes.quote(
            request.depot, request.customer, request.period, request.items, delivery=request.delivery
        )
        return 200, views.quote_view(quote)

    def create_booking(query: Query, body: Any) -> tuple[int, Any]:
        request = validation.hire_request(body)
        booking = services.bookings.create(
            request.depot, request.customer, request.period, request.items, delivery=request.delivery
        )
        return 201, views.booking_view(booking)

    def list_bookings(query: Query, body: Any) -> tuple[int, Any]:
        found = repos.bookings.all()
        if status := query.get("status"):
            found = [b for b in found if b.status == status]
        return 200, {"items": [views.booking_view(b) for b in found]}

    def read_booking(query: Query, body: Any, id: str) -> tuple[int, Any]:
        return 200, views.booking_view(repos.bookings.get(id))

    def checkout(query: Query, body: Any, id: str) -> tuple[int, Any]:
        return 200, views.booking_view(services.bookings.checkout(id))

    def receive(query: Query, body: Any, id: str) -> tuple[int, Any]:
        invoice = services.returns.receive(id, validation.damage_report(body))
        return 200, views.invoice_view(invoice)

    def extend(query: Query, body: Any, id: str) -> tuple[int, Any]:
        body = validation.require_object(body, {"end"})
        result = services.amendments.extend(id, parse_date(body.get("end"), "end"))
        view = views.booking_view(result.booking)
        return 200, {"booking": view, "additional": show(result.additional_cents)}

    def cancel(query: Query, body: Any, id: str) -> tuple[int, Any]:
        return 200, views.invoice_view(services.cancellations.cancel(id))

    def read_invoice(query: Query, body: Any, id: str) -> tuple[int, Any]:
        return 200, views.invoice_view(repos.invoices.get(id))

    def revenue(query: Query, body: Any) -> tuple[int, Any]:
        year, month = parse_month(query.get("month"))
        totals = services.reports.revenue(year, month)
        return 200, {"categories": {name: show(cents) for name, cents in totals.items()}}

    def overdue(query: Query, body: Any) -> tuple[int, Any]:
        if not query.get("depot"):
            raise ValidationError("depot is required")
        rows = services.reports.overdue(query["depot"])
        return 200, {"items": [{"booking": b.id, "due": b.end.isoformat(), "daysLate": n} for b, n in rows]}

    router.add("GET", "/depots", list_depots)
    router.add("GET", "/skus", list_skus)
    router.add("POST", "/quotes", create_quote)
    router.add("POST", "/bookings", create_booking)
    router.add("GET", "/bookings", list_bookings)
    router.add("GET", "/bookings/{id}", read_booking)
    router.add("POST", "/bookings/{id}/checkout", checkout)
    router.add("POST", "/bookings/{id}/return", receive)
    router.add("POST", "/bookings/{id}/extend", extend)
    router.add("POST", "/bookings/{id}/cancel", cancel)
    router.add("GET", "/invoices/{id}", read_invoice)
    router.add("GET", "/reports/revenue", revenue)
    router.add("GET", "/reports/overdue", overdue)
