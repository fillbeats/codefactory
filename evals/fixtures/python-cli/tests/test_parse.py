import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

from ledger.parse import ParseError, parse_amount, read_transactions
from tests.helpers import SAMPLE


class ParseAmountTest(unittest.TestCase):
    def test_plain_and_signed(self):
        self.assertEqual(parse_amount("12.50"), Decimal("12.50"))
        self.assertEqual(parse_amount("-3"), Decimal("-3"))

    def test_dollar_sign_and_thousands(self):
        self.assertEqual(parse_amount("$1,200.00"), Decimal("1200.00"))

    def test_rejects_text(self):
        with self.assertRaises(ParseError):
            parse_amount("twelve")


class ReadTransactionsTest(unittest.TestCase):
    def test_reads_sample(self):
        transactions = read_transactions(SAMPLE)
        self.assertEqual(len(transactions), 10)
        first = transactions[0]
        self.assertEqual(first.date, date(2024, 2, 28))
        self.assertEqual(first.category, "housing")
        self.assertEqual(first.amount, Decimal("-1450.00"))

    def _write(self, text: str) -> Path:
        handle = tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False, encoding="utf-8")
        with handle:
            handle.write(text)
        self.addCleanup(Path(handle.name).unlink)
        return Path(handle.name)

    def test_missing_column(self):
        path = self._write("date,description,amount\n2024-01-01,x,1\n")
        with self.assertRaisesRegex(ParseError, "missing column"):
            read_transactions(path)

    def test_bad_line_reports_line_number(self):
        path = self._write("date,description,category,amount\n2024-01-01,x,y,1\n2024-13-01,x,y,1\n")
        with self.assertRaisesRegex(ParseError, "line 3"):
            read_transactions(path)

    def test_empty_category(self):
        path = self._write("date,description,category,amount\n2024-01-01,x,,1\n")
        self.assertEqual(read_transactions(path)[0].category, "uncategorized")


if __name__ == "__main__":
    unittest.main()
