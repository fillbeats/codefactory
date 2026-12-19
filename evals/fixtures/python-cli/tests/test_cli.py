import unittest

from tests.helpers import SAMPLE, run_cli


class CliTest(unittest.TestCase):
    def test_summary(self):
        code, out, _ = run_cli("summary", str(SAMPLE))
        self.assertEqual(code, 0)
        self.assertEqual(
            out,
            "Transactions         10\n"
            "Income         8,459.99\n"
            "Expenses      -3,227.02\n"
            "Net            5,232.97\n",
        )

    def test_by_category_largest_spending_first(self):
        code, out, _ = run_cli("by-category", str(SAMPLE))
        self.assertEqual(code, 0)
        lines = out.splitlines()
        self.assertEqual(lines[0].split(), ["Category", "Count", "Total"])
        self.assertTrue(lines[2].startswith("housing"))
        self.assertTrue(lines[-1].startswith("income"))

    def test_filter_by_category(self):
        code, out, _ = run_cli("filter", str(SAMPLE), "--category", "groceries")
        self.assertEqual(code, 0)
        self.assertIn("2 transaction(s), total -202.42", out)

    def test_filter_nothing_matches(self):
        code, out, _ = run_cli("filter", str(SAMPLE), "--category", "travel")
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "No matching transactions.")

    def test_missing_file(self):
        code, _, err = run_cli("summary", "does-not-exist.csv")
        self.assertEqual(code, 1)
        self.assertIn("ledger:", err)

    def test_bad_date_is_a_usage_error(self):
        code, _, _ = run_cli("filter", str(SAMPLE), "--from", "March")
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
