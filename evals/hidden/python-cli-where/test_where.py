"""Hidden check for python-cli-where."""

import contextlib
import io
import re
import tempfile
import unittest
from pathlib import Path

from ledger.cli import main

CSV = '''date,description,category,amount
2024-01-05,Corner Farm Shop,Groceries,-12.10
2024-01-06,Supermarket,groceries,-80.00
2024-02-01,Salary,Income,"$1,200.00"
2024-02-02,"Rock and Roll ""Live""",Fun,-50.00
2024-02-03,and,Fun,-0.30
2024-03-01,Refund (shoes),Clothes,50.01
'''


class WhereTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "s.csv"
        self.path.write_text(CSV, encoding="utf-8")

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = main(["filter", str(self.path), *argv])
            except SystemExit as exit_:
                code = int(exit_.code or 0)
        return code, out.getvalue(), err.getvalue()

    def days(self, expression, *more):
        code, out, err = self.run_cli("--where", expression, *more)
        self.assertEqual(code, 0, f"{expression}: {err}")
        return [d[5:] for d in re.findall(r"^\d{4}-\d\d-\d\d", out, re.M)]

    def test_matches(self):
        cases = {
            'category = groceries and (amount < -50 or description ~ "farm shop")': ["01-05", "01-06"],
            "amount<-50": ["01-06"],
            "amount<=-50": ["01-06", "02-02"],
            "amount = -50": ["02-02"],
            "amount = -0.3": ["02-03"],
            "amount>50": ["02-01", "03-01"],
            'amount = "$1,200.00"': ["02-01"],
            "date>=2024-02-02 AND Date != 2024-02-03": ["02-02", "03-01"],
            "DESCRIPTION ~ MARKET": ["01-06"],
            "category != GROCERIES": ["02-01", "02-02", "02-03", "03-01"],
            'description = "and"': ["02-03"],
            "description = 'and' or description ~ 'and'": ["02-02", "02-03"],
            r'description ~ "\"live\""': ["02-02"],
            "description ~ '\"live\"'": ["02-02"],
            "description ~ '(shoes)'": ["03-01"],
        }
        for expression, expected in cases.items():
            with self.subTest(expression):
                self.assertEqual(self.days(expression), expected)

    def test_precedence(self):
        self.assertEqual(
            self.days("category = fun or category = groceries and amount < -50"), ["01-06", "02-02", "02-03"]
        )
        self.assertEqual(self.days("(category = fun or category = groceries) and amount < -50"), ["01-06"])
        self.assertEqual(self.days("not category = fun and amount < 0"), ["01-05", "01-06"])
        self.assertEqual(self.days("not (category = fun and amount < -1)")[-2:], ["02-03", "03-01"])
        self.assertEqual(self.days("not not category = income"), ["02-01"])

    def test_combines_with_the_other_filters(self):
        self.assertEqual(self.days("amount < 0", "--from", "2024-01-06", "--category", "groceries"), ["01-06"])

    def test_errors_name_the_column(self):
        cases = {
            "": 1,
            "colour = red": 1,
            "category = fun and colour = red": 20,
            "category < fun": 10,
            "amount ~ 5": 8,
            "amount = lots": 10,
            "date > yesterday": 8,
            "amount": 7,
            "amount =": 9,
            "amount = 5 6": 12,
            "(amount = 5": 12,
            "amount = 5)": 11,
            "amount = 5 and": 15,
            "category = 'fun": 12,
            "and amount = 5": 1,
        }
        for expression, column in cases.items():
            with self.subTest(expression):
                code, out, err = self.run_cli("--where", expression)
                self.assertEqual((code, out), (2, ""), err)
                self.assertRegex(err, rf"column {column}\b")

    def test_deep_nesting_does_not_crash(self):
        for expression in ("(" * 5000 + "amount = -50" + ")" * 5000, "not " * 5000 + "amount = -50"):
            code, out, err = self.run_cli("--where", expression)
            self.assertIn(code, (0, 2))
            if code == 2:
                self.assertRegex(err, r"column \d+")
            else:
                self.assertIn("1 transaction(s)", out)


if __name__ == "__main__":
    unittest.main()
