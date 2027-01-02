from tests.support import AppTestCase, instant


class BookingTest(AppTestCase):
    def test_book_and_read_back(self):
        booking = self.book()
        self.assertEqual((booking["status"], booking["end"]), ("confirmed", "2030-03-07"))
        self.assertEqual(self.call("GET", f"/bookings/{booking['id']}"), booking)

    def test_stock_is_held_through_the_cleaning_day(self):
        self.book(items=[{"sku": "tower", "quantity": 1}])
        self.call("POST", "/bookings", self.hire(start="2030-03-07", days=1, items=[{"sku": "tower", "quantity": 1}]), expect=409)
        self.book(start="2030-03-08", items=[{"sku": "tower", "quantity": 1}])

    def test_maintenance_holds_include_both_days(self):
        from datetime import date

        from hireline.domain.hold import MaintenanceHold

        hold = MaintenanceHold("h-1", "akl", "tower", 1, date(2030, 3, 9), date(2030, 3, 9))
        self.app.services.repos.holds.save(hold)
        tower = [{"sku": "tower", "quantity": 1}]
        self.call("POST", "/bookings", self.hire(start="2030-03-09", days=2, items=tower), expect=409)
        self.book(start="2030-03-11", days=2, items=tower)

    def test_closed_days_and_the_past_are_refused(self):
        self.call("POST", "/bookings", self.hire(start="2030-03-10"), expect=400)
        self.call("POST", "/bookings", self.hire(start="2030-02-27"), expect=400)

    def test_extending_charges_the_difference_at_the_booked_rate(self):
        booking = self.book()
        result = self.call("POST", f"/bookings/{booking['id']}/extend", {"end": "2030-03-08"})
        self.assertEqual(result["booking"]["end"], "2030-03-08")
        self.assertEqual(result["additional"], "37.95")

    def test_return_on_time(self):
        booking = self.book()
        self.clock.set(instant("2030-03-04T00:00:00"))
        self.call("POST", f"/bookings/{booking['id']}/checkout")
        self.clock.set(instant("2030-03-07T00:00:00"))
        invoice = self.call("POST", f"/bookings/{booking['id']}/return", {})
        self.assertEqual((invoice["total"], invoice["deposit"], invoice["balance"]), ("113.85", "100.00", "13.85"))
        self.assertEqual(invoice["issuedOn"], "2030-03-07")

    def test_return_late_with_damage(self):
        booking = self.book()
        self.clock.set(instant("2030-03-04T00:00:00"))
        self.call("POST", f"/bookings/{booking['id']}/checkout")
        self.clock.set(instant("2030-03-09T00:00:00"))
        overdue = self.call("GET", "/reports/overdue?depot=akl")["items"]
        self.assertEqual(overdue[0]["daysLate"], 2)
        damage = {"damage": [{"sku": "drill", "amount": "80.00"}]}
        invoice = self.call("POST", f"/bookings/{booking['id']}/return", damage)
        self.assertEqual([line["kind"] for line in invoice["lines"]], ["hire", "late", "damage"])
        self.assertEqual(invoice["lines"][1]["amount"], "99.00")

    def test_cancelling_at_short_notice_costs_a_quarter(self):
        booking = self.book()
        invoice = self.call("POST", f"/bookings/{booking['id']}/cancel")
        self.assertEqual(invoice["total"], "24.75")
        self.call("POST", f"/bookings/{booking['id']}/cancel", expect=422)
        report = self.call("GET", "/reports/revenue?month=2030-03")
        self.assertEqual(report["categories"], {"cancellation": "24.75"})
