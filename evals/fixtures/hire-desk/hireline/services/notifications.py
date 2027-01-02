"""Queue e-mails for the events customers care about."""

from __future__ import annotations

from typing import Any

from hireline.core.events import EventBus
from hireline.core.money import show
from hireline.storage.repositories import Repositories

TEMPLATES = {
    "booking.confirmed": "Booking {booking} is confirmed: pick up {start}, due back {end}.",
    "booking.extended": "Booking {booking} is now due back {end}.",
    "booking.returned": "Thanks for returning booking {booking}. Balance: {balance}.",
    "booking.cancelled": "Booking {booking} is cancelled. Balance: {balance}.",
}


class Notifier:
    def __init__(self, repos: Repositories, events: EventBus) -> None:
        self.repos = repos
        for name in TEMPLATES:
            events.subscribe(name, lambda payload, name=name: self._queue(name, payload))

    def _queue(self, name: str, payload: dict[str, Any]) -> None:
        booking = payload["booking"]
        invoice = payload.get("invoice")
        body = TEMPLATES[name].format(
            booking=booking.id,
            start=booking.start.isoformat(),
            end=booking.end.isoformat(),
            balance=show(invoice.balance_cents) if invoice else "",
        )
        message_id = self.repos.store.next_id("msg")
        to = self.repos.customers.get(booking.customer).email
        self.repos.store.put("outbox", message_id, {"id": message_id, "to": to, "event": name, "body": body})
