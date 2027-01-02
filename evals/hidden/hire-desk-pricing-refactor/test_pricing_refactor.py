"""Hidden check for hire-desk-pricing-refactor."""

import json
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from scenarios import all_results

from hireline.app import build_app
from hireline.core.clock import FixedClock
from hireline.seed import seed
from hireline.services.pricing import PriceCalculator

HIRE = {"depot": "akl", "customer": "c-ana", "start": "2030-03-04", "days": 3,
        "items": [{"sku": "drill", "quantity": 1}]}


def charge_by_the_day(self, day_cents, week_cents, days, quantity):
    return days * 100000


def half_off(self, tier, days):
    return 5000


def seven_cents(self, taxable_cents, tax_bp):
    return 7


class UnchangedTest(unittest.TestCase):
    def test_every_response_is_as_before(self):
        golden = json.loads((Path(__file__).parent / "golden.json").read_text())
        actual = json.loads(json.dumps(all_results()))
        self.assertEqual(set(actual), set(golden))
        for key in golden:
            with self.subTest(scenario=key):
                self.assertEqual(actual[key], golden[key])


class OnePlaceTest(unittest.TestCase):
    """Replacing a method must change every document, which it cannot if a copy of the rule remains."""

    def documents(self):
        clock = FixedClock(datetime.fromisoformat("2030-03-01T00:00:00+00:00"))
        app = build_app(clock=clock)
        seed(app.services.repos)
        quote = app.handle("POST", "/quotes", HIRE)[1]
        first = app.handle("POST", "/bookings", HIRE)[1]["id"]
        second = app.handle("POST", "/bookings", HIRE)[1]["id"]
        extension = app.handle("POST", f"/bookings/{first}/extend", {"end": "2030-03-08"})[1]
        cancellation = app.handle("POST", f"/bookings/{second}/cancel")[1]
        clock.set(datetime.fromisoformat("2030-03-04T00:00:00+00:00"))
        app.handle("POST", f"/bookings/{first}/checkout")
        invoice = app.handle("POST", f"/bookings/{first}/return", {})[1]
        return quote, extension, cancellation, invoice

    def test_hire_charge(self):
        with mock.patch.object(PriceCalculator, "hire_charge", charge_by_the_day):
            quote, extension, cancellation, invoice = self.documents()
        self.assertEqual(quote["lines"][0]["gross"], "3000.00")
        self.assertEqual(extension["additional"], "1150.00")
        self.assertEqual(cancellation["lines"][0]["amount"], "750.00")
        self.assertEqual(invoice["lines"][0]["amount"], "4000.00")

    def test_discount(self):
        with mock.patch.object(PriceCalculator, "discount_bp", half_off):
            quote, extension, cancellation, invoice = self.documents()
        self.assertEqual(quote["lines"][0]["net"], "49.50")
        self.assertEqual(extension["additional"], "18.97")
        self.assertEqual(cancellation["lines"][0]["amount"], "12.38")
        self.assertEqual(invoice["lines"][0]["amount"], "66.00")

    def test_tax(self):
        with mock.patch.object(PriceCalculator, "tax", seven_cents):
            quote, extension, _, invoice = self.documents()
        self.assertEqual(quote["tax"], "0.07")
        self.assertEqual(extension["additional"], "33.00")
        self.assertEqual(invoice["tax"], "0.07")


if __name__ == "__main__":
    unittest.main()
