"""Hidden check for hire-desk-depot-dates: calendar dates are the depot's."""

import unittest
from datetime import datetime

from hireline.app import build_app
from hireline.core.clock import FixedClock
from hireline.seed import seed


def instant(text):
    return datetime.fromisoformat(text)


class DepotDatesTest(unittest.TestCase):
    def setUp(self):
        self.clock = FixedClock(instant("2030-02-01T12:00:00+00:00"))
        self.app = build_app(clock=self.clock)
        seed(self.app.services.repos)

    def call(self, method, target, body=None, expect=200):
        status, payload = self.app.handle(method, target, body)
        self.assertEqual(status, expect, payload)
        return payload

    def book(self, depot, start, days=2):
        body = {"depot": depot, "customer": "c-ana", "start": start, "days": days,
                "items": [{"sku": "drill", "quantity": 1}]}
        return self.call("POST", "/bookings", body, 201)["id"]

    def returned(self, depot, out_at, back_at):
        booking = self.book(depot, "2030-03-04")  # due 2030-03-06
        self.clock.set(instant(out_at))
        self.call("POST", f"/bookings/{booking}/checkout")
        self.clock.set(instant(back_at))
        return self.call("POST", f"/bookings/{booking}/return", {})

    def kinds(self, invoice):
        return [line["kind"] for line in invoice["lines"]]

    def test_evening_return_on_the_due_day_in_denver_is_on_time(self):
        invoice = self.returned("den", "2030-03-04T10:00:00-07:00", "2030-03-06T21:00:00-07:00")
        self.assertEqual(self.kinds(invoice), ["hire"])
        self.assertEqual(invoice["issuedOn"], "2030-03-06")

    def test_early_return_the_next_day_in_auckland_is_late(self):
        invoice = self.returned("akl", "2030-03-04T10:00:00+13:00", "2030-03-07T08:00:00+13:00")
        self.assertEqual(self.kinds(invoice), ["hire", "late"])
        self.assertEqual(invoice["lines"][1]["amount"], "49.50")
        self.assertEqual(invoice["issuedOn"], "2030-03-07")

    def test_return_is_reported_in_the_depots_month(self):
        booking = self.book("akl", "2030-03-29", 3)  # due 2030-04-01
        self.clock.set(instant("2030-03-29T10:00:00+13:00"))
        self.call("POST", f"/bookings/{booking}/checkout")
        self.clock.set(instant("2030-04-01T09:00:00+13:00"))
        self.call("POST", f"/bookings/{booking}/return", {})
        self.assertEqual(self.call("GET", "/reports/revenue?month=2030-03")["categories"], {})
        self.assertIn("power-tools", self.call("GET", "/reports/revenue?month=2030-04")["categories"])

    def cancel(self, depot, start, at):
        booking = self.book(depot, start)
        self.clock.set(instant(at))
        return self.call("POST", f"/bookings/{booking}/cancel")

    def test_denver_evening_cancellation_with_seven_days_notice_is_free(self):
        invoice = self.cancel("den", "2030-03-12", "2030-03-05T20:00:00-07:00")
        self.assertEqual((invoice["total"], invoice["issuedOn"]), ("0.00", "2030-03-05"))

    def test_denver_evening_cancellation_with_two_days_notice_costs_a_quarter(self):
        invoice = self.cancel("den", "2030-03-12", "2030-03-10T20:00:00-07:00")
        self.assertEqual(invoice["total"], "16.50")

    def test_auckland_morning_cancellation_with_six_days_notice_costs_a_quarter(self):
        invoice = self.cancel("akl", "2030-03-12", "2030-03-06T08:00:00+13:00")
        self.assertEqual(invoice["total"], "16.50")


if __name__ == "__main__":
    unittest.main()
