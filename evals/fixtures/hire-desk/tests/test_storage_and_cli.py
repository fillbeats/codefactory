import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from hireline.cli import main
from hireline.core.clock import FixedClock
from tests.support import instant


class CliTest(unittest.TestCase):
    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = main(["--data", str(self.data), *args], clock=FixedClock(instant("2030-03-01T00:00:00")))
        return code, out.getvalue()

    def test_a_booking_survives_between_commands(self):
        with tempfile.TemporaryDirectory() as folder:
            self.data = Path(folder) / "shop.json"
            self.assertEqual(self.run_cli("seed")[0], 0)
            hire = ["--depot", "akl", "--customer", "c-ana", "--start", "2030-03-04", "--days", "2"]
            code, out = self.run_cli("book", *hire, "--item", "drill:2")
            self.assertEqual(code, 0)
            booking = json.loads(out)
            code, out = self.run_cli("cancel", booking["id"])
            self.assertEqual((code, json.loads(out)["total"]), (0, "33.00"))
            self.assertEqual(self.run_cli("cancel", "bk-99")[0], 1)
