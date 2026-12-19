"""Hidden check for python-cli-summary-json."""

import contextlib
import io
import json
import unittest
from pathlib import Path

from ledger.cli import main

DATA = Path(__file__).parent / "data.csv"


def run(*argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        try:
            code = main(list(argv))
        except SystemExit as exit_:
            code = int(exit_.code or 0)
    return code, out.getvalue()


class SummaryJsonTest(unittest.TestCase):
    def test_json_output(self):
        code, out = run("summary", str(DATA), "--format", "json")
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(
            data,
            {"transactions": 4, "income": "3250.50", "expenses": "-1236.96", "net": "2013.54"},
        )
        self.assertIsInstance(data["transactions"], int)

    def test_text_is_still_the_default(self):
        code, out = run("summary", str(DATA))
        self.assertEqual(code, 0)
        self.assertEqual(
            out,
            "Transactions          4\n"
            "Income         3,250.50\n"
            "Expenses      -1,236.96\n"
            "Net            2,013.54\n",
        )

    def test_explicit_text(self):
        _, default = run("summary", str(DATA))
        code, text = run("summary", str(DATA), "--format", "text")
        self.assertEqual(code, 0)
        self.assertEqual(text, default)

    def test_unknown_format_is_a_usage_error(self):
        code, _ = run("summary", str(DATA), "--format", "xml")
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
