"""Hidden check for hire-desk-next-available."""

import contextlib
import io
import json
import random
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

from hireline.app import build_app
from hireline.cli import main
from hireline.core.clock import FixedClock
from hireline.domain.hold import MaintenanceHold
from hireline.seed import seed


def instant(text):
    return datetime.fromisoformat(text)


def hire(sku, start, days, quantity=1, depot="akl"):
    return {"depot": depot, "customer": "c-ana", "start": start, "days": days,
            "items": [{"sku": sku, "quantity": quantity}]}


class Base(unittest.TestCase):
    def setUp(self):
        self.app, self.clock = self.fresh()

    def fresh(self, now="2030-03-01T00:00:00+00:00"):
        clock = FixedClock(instant(now))
        app = build_app(clock=clock)
        seed(app.services.repos)
        return app, clock

    def call(self, method, target, body=None, expect=200):
        status, payload = self.app.handle(method, target, body)
        self.assertEqual(status, expect, payload)
        return payload

    def book(self, *args, **kwargs):
        return self.call("POST", "/bookings", hire(*args, **kwargs), 201)["id"]

    def next(self, sku, days, quantity=1, depot="akl", start=None):
        target = f"/availability/next?depot={depot}&sku={sku}&quantity={quantity}&days={days}"
        return self.call("GET", target + (f"&from={start}" if start else ""))

    def hold(self, sku, first, last, quantity=1, depot="akl"):
        record = MaintenanceHold(f"h-{first}", depot, sku, quantity, date.fromisoformat(first), date.fromisoformat(last))
        self.app.services.repos.holds.save(record)


class SearchTest(Base):
    def test_shape_and_closed_return_day(self):
        # 1 March is a Friday; two days would end on Sunday, and Sunday cannot be a start.
        self.assertEqual(self.next("drill", 2), {"depot": "akl", "sku": "drill", "start": "2030-03-02",
                                                 "end": "2030-03-04"})

    def test_turnaround_on_both_sides(self):
        self.book("tower", "2030-03-08", 3)  # due 11, being cleaned on 11
        self.assertEqual(self.next("tower", 3, start="2030-03-04")["start"], "2030-03-04")  # due 7, cleaned 7
        self.assertEqual(self.next("tower", 4, start="2030-03-04")["start"], "2030-03-12")

    def test_maintenance_includes_both_days(self):
        self.hold("tower", "2030-03-06", "2030-03-07")
        self.assertEqual(self.next("tower", 1, start="2030-03-05")["start"], "2030-03-08")

    def test_overlapping_hires_are_counted_per_day_not_summed(self):
        self.book("drill", "2030-03-04", 1, 2)
        self.book("drill", "2030-03-07", 1, 2)
        self.assertEqual(self.next("drill", 4, 2, start="2030-03-04")["start"], "2030-03-04")

    def test_holidays_and_today_at_the_depot(self):
        self.app, self.clock = self.fresh("2030-07-04T03:00:00+00:00")  # still 3 July in Denver
        self.assertEqual(self.next("drill", 1, depot="den", start="2030-01-01")["start"], "2030-07-05")
        self.assertEqual(self.next("drill", 2, depot="den")["start"], "2030-07-03")

    def test_none_found(self):
        nothing = {"start": None, "end": None}
        self.assertLessEqual(nothing.items(), self.next("tower", 1, 2).items())
        self.assertLessEqual(nothing.items(), self.next("sander", 1, depot="den").items())

    def test_search_stops_after_365_days(self):
        self.hold("tower", "2030-03-01", "2031-03-03")
        self.assertIsNone(self.next("tower", 1)["start"])  # 4 March 2031 is 368 days on
        self.app, self.clock = self.fresh()
        self.hold("tower", "2030-03-01", "2031-02-26")
        self.assertEqual(self.next("tower", 1)["start"], "2031-02-27")

    def test_bad_requests(self):
        good = {"depot": "akl", "sku": "drill", "quantity": "1", "days": "2"}

        def ask(expect, **changes):
            query = "&".join(f"{k}={v}" for k, v in {**good, **changes}.items() if v is not None)
            self.call("GET", f"/availability/next?{query}", expect=expect)

        for name in good:
            ask(400, **{name: None})
        for changes in ({"quantity": "0"}, {"quantity": "x"}, {"days": "-1"}, {"days": "1.5"}, {"days": "181"},
                        {"from": "2030-13-01"}, {"from": "soon"}):
            ask(400, **changes)
        ask(404, depot="nowhere")
        ask(404, sku="nothing")

    def test_agrees_with_booking(self):
        rng = random.Random(7)
        for case in range(60):
            bookings = [
                hire("drill", (date(2030, 3, 2) + timedelta(rng.randrange(40))).isoformat(),
                     rng.randrange(1, 8), rng.randrange(1, 4))
                for _ in range(14)
            ]
            held = (date(2030, 3, 1) + timedelta(rng.randrange(40))).isoformat()
            quantity, days = rng.randrange(1, 5), rng.randrange(1, 10)

            def world():
                self.app, self.clock = self.fresh()
                for body in bookings:
                    self.app.handle("POST", "/bookings", body)
                self.hold("drill", held, held)

            world()
            answer = self.next("drill", days, quantity)["start"]
            day = date(2030, 3, 1)
            while self.app.handle("POST", "/bookings", hire("drill", day.isoformat(), days, quantity))[0] != 201:
                day += timedelta(1)
                self.assertLess(day, date(2031, 1, 1))
            with self.subTest(case=case):
                self.assertEqual(answer, day.isoformat())


class OverdueTest(Base):
    def overdue_tower(self):
        booking = self.book("tower", "2030-03-04", 1)  # due 5 March
        self.clock.set(instant("2030-03-04T00:00:00+00:00"))
        self.call("POST", f"/bookings/{booking}/checkout")
        self.clock.set(instant("2030-03-11T00:00:00+00:00"))  # Monday in Auckland, six days late
        return booking

    def test_search_and_booking_treat_it_as_due_tomorrow(self):
        self.overdue_tower()
        self.assertEqual(self.next("tower", 1)["start"], "2030-03-13")
        self.call("POST", "/bookings", hire("tower", "2030-03-11", 1), 409)
        self.call("POST", "/bookings", hire("tower", "2030-03-12", 1), 409)
        self.book("tower", "2030-03-13", 1)

    def test_extending_cannot_run_into_it(self):
        repos = self.app.services.repos
        later = self.book("tower", "2030-03-25", 1)
        late = self.overdue_tower()
        # Make the later hire one that is already running beside the overdue one.
        record = repos.bookings.get(later)
        record.start, record.end = date(2030, 3, 8), date(2030, 3, 11)
        repos.bookings.save(record)
        self.call("POST", f"/bookings/{later}/extend", {"end": "2030-03-12"}, 409)
        self.assertEqual(self.call("GET", f"/bookings/{late}")["end"], "2030-03-05")

    def test_returned_gear_is_free_again(self):
        booking = self.overdue_tower()
        self.call("POST", f"/bookings/{booking}/return", {})
        self.assertEqual(self.next("tower", 1)["start"], "2030-03-11")

    def test_due_today_is_not_overdue(self):
        booking = self.book("tower", "2030-03-04", 1)
        self.clock.set(instant("2030-03-04T00:00:00+00:00"))
        self.call("POST", f"/bookings/{booking}/checkout")
        self.clock.set(instant("2030-03-05T00:00:00+00:00"))
        self.assertEqual(self.next("tower", 1)["start"], "2030-03-06")


class CliTest(unittest.TestCase):
    def test_command(self):
        with tempfile.TemporaryDirectory() as folder:
            def run(*args):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = main(["--data", str(Path(folder) / "s.json"), *args],
                                clock=FixedClock(instant("2030-03-01T00:00:00+00:00")))
                self.assertEqual(code, 0)
                return out.getvalue()

            run("seed")
            args = ["next-available", "--depot", "akl", "--sku", "drill", "--quantity", "1", "--days", "3"]
            self.assertEqual(json.loads(run(*args)), {"depot": "akl", "sku": "drill", "start": "2030-03-01",
                                                      "end": "2030-03-04"})
            self.assertEqual(json.loads(run(*args, "--from", "2030-03-08"))["start"], "2030-03-08")


if __name__ == "__main__":
    unittest.main()
