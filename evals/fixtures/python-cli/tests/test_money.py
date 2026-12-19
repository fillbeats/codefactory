import unittest
from decimal import Decimal

from ledger.money import format_money


class FormatMoneyTest(unittest.TestCase):
    def test_formats(self):
        self.assertEqual(format_money(Decimal("1234.5")), "1,234.50")
        self.assertEqual(format_money(Decimal("-3")), "-3.00")
        self.assertEqual(format_money(Decimal("0")), "0.00")

    def test_rounds_half_up(self):
        self.assertEqual(format_money(Decimal("2.675")), "2.68")
        self.assertEqual(format_money(Decimal("-2.675")), "-2.68")


if __name__ == "__main__":
    unittest.main()
