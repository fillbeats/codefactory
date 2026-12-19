import contextlib
import io
from pathlib import Path

from ledger.cli import main

SAMPLE = Path(__file__).parent / "data" / "sample.csv"


def run_cli(*argv: str) -> tuple[int, str, str]:
    """Run ledger.cli.main and capture (exit code, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = main(list(argv))
        except SystemExit as exit_:
            code = int(exit_.code or 0)
    return code, out.getvalue(), err.getvalue()
