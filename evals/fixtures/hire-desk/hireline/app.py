"""Build the application from a store and a clock."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from hireline.api import handlers
from hireline.api.router import Router
from hireline.core.clock import Clock
from hireline.core.errors import HireError
from hireline.core.events import EventBus
from hireline.services.amendments import AmendmentService
from hireline.services.availability import AvailabilityService
from hireline.services.bookings import BookingService
from hireline.services.cancellations import CancellationService
from hireline.services.invoicing import InvoicingService
from hireline.services.notifications import Notifier
from hireline.services.quotes import QuoteService
from hireline.services.reports import ReportService
from hireline.services.returns import ReturnService
from hireline.storage.repositories import Repositories
from hireline.storage.store import Store


@dataclass
class Services:
    repos: Repositories
    availability: AvailabilityService
    quotes: QuoteService
    bookings: BookingService
    amendments: AmendmentService
    returns: ReturnService
    cancellations: CancellationService
    reports: ReportService


class App:
    def __init__(self, services: Services) -> None:
        self.services = services
        self.router = Router()
        handlers.register(self.router, services)

    def handle(self, method: str, target: str, body: Any = None) -> tuple[int, Any]:
        """`target` is a path with an optional query string. Returns a status and a JSON-compatible body."""
        parts = urlsplit(target)
        try:
            handler, params = self.router.match(method, parts.path)
            return handler(dict(parse_qsl(parts.query)), body, **params)
        except HireError as error:
            return error.status, {"error": {"code": error.code, "message": error.message}}


def build_app(store: Store | None = None, clock: Clock | None = None) -> App:
    repos = Repositories(store or Store())
    clock = clock or Clock()
    events = EventBus()
    Notifier(repos, events)
    availability = AvailabilityService(repos)
    invoicing = InvoicingService(repos)
    return App(
        Services(
            repos=repos,
            availability=availability,
            quotes=QuoteService(repos),
            bookings=BookingService(repos, availability, clock, events),
            amendments=AmendmentService(repos, availability, events),
            returns=ReturnService(repos, invoicing, clock, events),
            cancellations=CancellationService(repos, invoicing, clock, events),
            reports=ReportService(repos, clock),
        )
    )
