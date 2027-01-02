"""Hidden check for hire-desk-damage-waiver."""

import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from hireline.app import build_app
from hireline.cli import main
from hireline.core.clock import FixedClock
from hireline.seed import seed
from hireline.storage.store import FileStore


def noon(day):
    return datetime.fromisoformat(f"{day}T00:00:00+00:00")  # 13:00 in Auckland


def hire(**overrides):
    body = {"depot": "akl", "customer": "c-ana", "start": "2030-03-04", "days": 3,
            "items": [{"sku": "drill", "quantity": 1}]}
    body.update(overrides)
    return body


class WaiverTest(unittest.TestCase):
    def setUp(self):
        self.clock = FixedClock(noon("2030-03-01"))
        self.app = build_app(clock=self.clock)
        seed(self.app.services.repos)

    def call(self, method, target, body=None, expect=200):
        status, payload = self.app.handle(method, target, body)
        self.assertEqual(status, expect, payload)
        return payload

    def book(self, **overrides):
        return self.call("POST", "/bookings", hire(**overrides), 201)

    def quote(self, **overrides):
        return self.call("POST", "/quotes", hire(**overrides))

    def give_back(self, booking, damage=(), on="2030-03-07"):
        self.clock.set(noon("2030-03-04"))
        self.call("POST", f"/bookings/{booking}/checkout")
        self.clock.set(noon(on))
        report = {"damage": [{"sku": sku, "amount": amount} for sku, amount in damage]}
        return self.call("POST", f"/bookings/{booking}/return", report)

    def amounts(self, invoice, kind):
        return [line["amount"] for line in invoice["lines"] if line["kind"] == kind]

    def test_quote(self):
        quote = self.quote(waiver=True)
        self.assertEqual((quote["waiverFee"], quote["tax"], quote["total"]), ("8.91", "16.19", "124.10"))
        plain = self.quote()
        self.assertEqual((plain["waiverFee"], plain["total"]), ("0.00", "113.85"))

    def test_minimum_discount_delivery_and_whole_document(self):
        self.assertEqual(self.quote(waiver=True, days=1)["waiverFee"], "3.00")
        trade = self.quote(waiver=True, customer="c-bo", delivery=True)
        self.assertEqual(trade["waiverFee"], "8.02")
        two = [{"sku": "drill", "quantity": 1}, {"sku": "mixer", "quantity": 1}]
        self.assertEqual(self.quote(waiver=True, days=1, items=two)["waiverFee"], "7.92")

    def test_validation(self):
        for bad in ("yes", 1, None):
            self.call("POST", "/quotes", hire(waiver=bad), 400)
            self.call("POST", "/bookings", hire(waiver=bad), 400)

    def test_booking_shows_the_choice(self):
        with_it = self.book(waiver=True)
        without = self.book()
        self.assertIs(with_it["waiver"], True)
        self.assertIs(without["waiver"], False)
        self.assertIs(self.call("GET", f"/bookings/{with_it['id']}")["waiver"], True)

    def test_invoice_and_revenue(self):
        invoice = self.give_back(self.book(waiver=True)["id"])
        self.assertEqual(self.amounts(invoice, "waiver"), ["8.91"])
        self.assertEqual((invoice["tax"], invoice["total"]), ("16.19", "124.10"))
        categories = self.call("GET", "/reports/revenue?month=2030-03")["categories"]
        self.assertEqual(categories, {"power-tools": "99.00", "waiver": "8.91"})

    def test_no_waiver_line_without_one(self):
        invoice = self.give_back(self.book()["id"], damage=[("drill", "80.00")])
        self.assertEqual(self.amounts(invoice, "waiver"), [])
        self.assertEqual(self.amounts(invoice, "damage"), ["80.00"])

    def test_damage_is_capped_across_the_booking(self):
        items = [{"sku": "drill", "quantity": 1}, {"sku": "mixer", "quantity": 1}]
        booking = self.book(waiver=True, items=items)
        invoice = self.give_back(booking["id"], damage=[("drill", "30.00"), ("mixer", "45.00")], on="2030-03-08")
        self.assertAlmostEqual(sum(float(a) for a in self.amounts(invoice, "damage")), 50.0)
        self.assertEqual(self.amounts(invoice, "late"), ["49.50", "82.50"])

    def test_small_damage_is_charged_as_reported(self):
        invoice = self.give_back(self.book(waiver=True)["id"], damage=[("drill", "20.00")])
        self.assertEqual(self.amounts(invoice, "damage"), ["20.00"])

    def test_extension_recalculates_the_fee(self):
        booking = self.book(waiver=True)
        result = self.call("POST", f"/bookings/{booking['id']}/extend", {"end": "2030-03-08"})
        self.assertEqual(result["additional"], "41.36")
        self.assertIs(result["booking"]["waiver"], True)
        invoice = self.give_back(booking["id"], on="2030-03-08")
        self.assertEqual(self.amounts(invoice, "waiver"), ["11.88"])

    def test_cancellation_does_not_charge_the_waiver(self):
        booking = self.book(waiver=True)
        invoice = self.call("POST", f"/bookings/{booking['id']}/cancel")
        self.assertEqual((invoice["total"], self.amounts(invoice, "waiver")), ("24.75", []))


class StorageAndCliTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "shop.json"

    def app(self):
        return build_app(FileStore(self.path), FixedClock(noon("2030-03-01")))

    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["--data", str(self.path), *args], clock=FixedClock(noon("2030-03-01")))
        self.assertEqual(code, 0)
        return json.loads(out.getvalue() or "null")

    def test_the_choice_survives_a_restart(self):
        app = self.app()
        seed(app.services.repos)
        _, booking = app.handle("POST", "/bookings", hire(waiver=True))
        again = self.app()
        self.assertIs(again.handle("GET", f"/bookings/{booking['id']}")[1]["waiver"], True)

    def test_old_bookings_still_load(self):
        app = self.app()
        seed(app.services.repos)
        app.services.repos.store.put("bookings", "bk-9", {
            "id": "bk-9", "depot": "akl", "customer": "c-ana", "start": "2030-03-04", "end": "2030-03-07",
            "tier": "standard", "tax_bp": 1500, "delivery_cents": 0,
            "lines": [{"sku": "drill", "quantity": 1, "day_cents": 3300, "week_cents": 13900,
                       "deposit_cents": 10000}],
            "status": "confirmed", "created_at": "2030-02-01T00:00:00+00:00", "checked_out_at": None,
            "returned_at": None, "cancelled_at": None,
        })
        again = self.app()
        status, booking = again.handle("GET", "/bookings/bk-9")
        self.assertEqual((status, booking["waiver"]), (200, False))
        status, result = again.handle("POST", "/bookings/bk-9/extend", {"end": "2030-03-08"})
        self.assertEqual((status, result["additional"]), (200, "37.95"))

    def test_command_line(self):
        self.run_cli("seed")
        args = ["--depot", "akl", "--customer", "c-ana", "--start", "2030-03-04", "--days", "3", "--item", "drill"]
        self.assertEqual(self.run_cli("quote", *args, "--waiver")["waiverFee"], "8.91")
        self.assertEqual(self.run_cli("quote", *args)["waiverFee"], "0.00")
        self.assertIs(self.run_cli("book", *args, "--waiver")["waiver"], True)


if __name__ == "__main__":
    unittest.main()
