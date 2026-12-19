"""Hidden check for python-cli-table-refactor: same output, one shared table function."""

import contextlib
import io
import unittest
from pathlib import Path

from ledger.cli import main

GOLDEN = Path(__file__).parent / "golden"
SAMPLE = Path.cwd() / "tests" / "data" / "sample.csv"
REPORT_SOURCE = Path.cwd() / "ledger" / "report.py"

COMMANDS = {
    "summary": ["summary", str(SAMPLE)],
    "by-category": ["by-category", str(SAMPLE)],
    "filter-all": ["filter", str(SAMPLE)],
    "filter-groceries": ["filter", str(SAMPLE), "--category", "groceries"],
    "filter-none": ["filter", str(SAMPLE), "--category", "travel"],
}


class OutputUnchangedTest(unittest.TestCase):
    def test_outputs_are_byte_identical(self):
        for name, argv in COMMANDS.items():
            with self.subTest(command=name):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = main(argv)
                self.assertEqual(code, 0)
                self.assertEqual(out.getvalue(), (GOLDEN / f"{name}.txt").read_text(encoding="utf-8"))


class FormatTableTest(unittest.TestCase):
    def test_format_table(self):
        from ledger.table import format_table

        table = format_table(["Name", "Qty", "Price"], [["apple", "3", "1.20"], ["banana", "12", "0.50"]], {1, 2})
        self.assertEqual(
            table,
            "Name    Qty  Price\n"
            "------  ---  -----\n"
            "apple     3   1.20\n"
            "banana   12   0.50",
        )

    def test_left_aligned_by_default(self):
        from ledger.table import format_table

        table = format_table(["A", "B"], [["x", "yyy"]])
        self.assertEqual(table.splitlines()[2].rstrip(), "x  yyy")

    def test_report_uses_it_for_the_tables(self):
        source = REPORT_SOURCE.read_text(encoding="utf-8")
        self.assertIn("format_table", source)
        self.assertGreaterEqual(source.count("format_table("), 2, "both header tables should use format_table")
        self.assertLessEqual(source.count(".ljust("), 1, "column alignment code should live in ledger/table.py")


if __name__ == "__main__":
    unittest.main()
