"""A seeded application with a clock the test controls."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from hireline.app import build_app
from hireline.core.clock import FixedClock
from hireline.seed import seed


def instant(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


class AppTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FixedClock(instant("2030-03-01T00:00:00"))
        self.app = build_app(clock=self.clock)
        seed(self.app.services.repos)

    def call(self, method: str, target: str, body=None, *, expect: int = 200):
        status, payload = self.app.handle(method, target, body)
        self.assertEqual(status, expect, payload)
        return payload

    def hire(self, **overrides):
        body = {
            "depot": "akl",
            "customer": "c-ana",
            "start": "2030-03-04",
            "days": 3,
            "items": [{"sku": "drill", "quantity": 1}],
        }
        body.update(overrides)
        return body

    def book(self, **overrides):
        return self.call("POST", "/bookings", self.hire(**overrides), expect=201)
