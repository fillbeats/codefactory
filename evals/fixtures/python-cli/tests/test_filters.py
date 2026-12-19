import unittest
from datetime import date

from ledger.filters import filter_transactions
from ledger.parse import read_transactions
from tests.helpers import SAMPLE


class FilterTest(unittest.TestCase):
    def setUp(self):
        self.transactions = read_transactions(SAMPLE)

    def test_no_filters_keeps_everything(self):
        self.assertEqual(len(filter_transactions(self.transactions)), 10)

    def test_start_is_inclusive(self):
        result = filter_transactions(self.transactions, start=date(2024, 3, 31))
        self.assertEqual([t.description for t in result], ["Rent March", "Salary April"])

    def test_date_range(self):
        result = filter_transactions(self.transactions, start=date(2024, 3, 5), end=date(2024, 3, 16))
        self.assertEqual([t.description for t in result], ["Coffee", "Electricity", "Grocer"])

    def test_category_is_case_insensitive(self):
        result = filter_transactions(self.transactions, category="GROCERIES")
        self.assertEqual(len(result), 2)


if __name__ == "__main__":
    unittest.main()
