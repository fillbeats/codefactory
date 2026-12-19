"""Hidden check for python-cli-date-filter."""

import contextlib
import io
import unittest
from datetime import date
from pathlib import Path

from ledger.cli import main
from ledger.filters import filter_transactions
from ledger.parse import read_transactions

SAMPLE = Path.cwd() / "tests" / "data" / "sample.csv"


class DateFilterTest(unittest.TestCase):
    def setUp(self):
        self.transactions = read_transactions(SAMPLE)

    def test_end_date_is_inclusive(self):
        result = filter_transactions(self.transactions, start=date(2024, 3, 1), end=date(2024, 3, 31))
        self.assertEqual(len(result), 8)
        self.assertEqual(result[-1].description, "Rent March")

    def test_single_day_range(self):
        result = filter_transactions(self.transactions, start=date(2024, 3, 9), end=date(2024, 3, 9))
        self.assertEqual([t.description for t in result], ["Electricity"])

    def test_start_still_inclusive_and_bounds_respected(self):
        result = filter_transactions(self.transactions, start=date(2024, 2, 28), end=date(2024, 3, 1))
        self.assertEqual([t.description for t in result], ["Rent February", "Salary March"])

    def test_cli(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["filter", str(SAMPLE), "--from", "2024-03-01", "--to", "2024-03-31"])
        self.assertEqual(code, 0)
        self.assertIn("Rent March", out.getvalue())
        self.assertIn("8 transaction(s), total 2,482.97", out.getvalue())


if __name__ == "__main__":
    unittest.main()
