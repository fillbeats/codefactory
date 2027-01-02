from tests.support import AppTestCase


class QuoteTest(AppTestCase):
    def test_days_then_weeks(self):
        quote = self.call("POST", "/quotes", self.hire(days=3))
        self.assertEqual(quote["lines"][0]["gross"], "99.00")
        self.assertEqual(quote["tax"], "14.85")
        self.assertEqual(quote["total"], "113.85")

    def test_the_rest_of_a_week_never_costs_more_than_a_week(self):
        quote = self.call("POST", "/quotes", self.hire(days=12))
        self.assertEqual(quote["lines"][0]["gross"], "278.00")

    def test_tier_discount_and_delivery(self):
        quote = self.call("POST", "/quotes", self.hire(customer="c-bo", delivery=True))
        self.assertEqual(quote["lines"][0]["discount"], "9.90")
        self.assertEqual(quote["delivery"], "45.00")

    def test_bad_requests(self):
        self.call("POST", "/quotes", self.hire(days=0), expect=400)
        self.call("POST", "/quotes", self.hire(items=[]), expect=400)
        self.call("POST", "/quotes", self.hire(colour="red"), expect=400)
        self.call("POST", "/quotes", self.hire(customer="nobody"), expect=404)
