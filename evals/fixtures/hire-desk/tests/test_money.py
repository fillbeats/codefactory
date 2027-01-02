import unittest

from hireline.core import money
from hireline.core.errors import ValidationError


class MoneyTest(unittest.TestCase):
    def test_parse_and_show(self):
        self.assertEqual(money.parse("12.5"), 1250)
        self.assertEqual(money.show(1250), "12.50")
        self.assertEqual(money.show(-5), "-0.05")

    def test_rejects_other_shapes(self):
        for text in ("-1", "1,000", "1.234", "", None, 5):
            with self.assertRaises(ValidationError):
                money.parse(text)

    def test_percentages_round_half_up(self):
        self.assertEqual(money.percent_of(5, 1000), 1)
        self.assertEqual(money.percent_of(4, 1000), 0)
