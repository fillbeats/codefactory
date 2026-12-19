import argparse
import sys
from collections.abc import Sequence

from ledger import __version__
from ledger.filters import filter_transactions
from ledger.parse import ParseError, parse_date, read_transactions
from ledger.report import category_report, summary_report, transactions_report


def _date_arg(text: str):
    try:
        return parse_date(text)
    except ParseError as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ledger", description="Reports for CSV bank statements.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    summary = commands.add_parser("summary", help="transactions, income, expenses and net")
    summary.add_argument("file", help="statement CSV")

    by_category = commands.add_parser("by-category", help="count and total per category")
    by_category.add_argument("file", help="statement CSV")

    filter_cmd = commands.add_parser("filter", help="list matching transactions")
    filter_cmd.add_argument("file", help="statement CSV")
    filter_cmd.add_argument("--from", dest="start", type=_date_arg, help="first date, inclusive (YYYY-MM-DD)")
    filter_cmd.add_argument("--to", dest="end", type=_date_arg, help="last date, inclusive (YYYY-MM-DD)")
    filter_cmd.add_argument("--category", help="only this category (case-insensitive)")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI. Returns the process exit code: 0 on success, 1 on bad input, 2 on usage errors."""
    args = build_parser().parse_args(argv)
    try:
        transactions = read_transactions(args.file)
    except (OSError, ParseError) as error:
        print(f"ledger: {error}", file=sys.stderr)
        return 1

    if args.command == "summary":
        print(summary_report(transactions))
    elif args.command == "by-category":
        print(category_report(transactions))
    elif args.command == "filter":
        selected = filter_transactions(transactions, start=args.start, end=args.end, category=args.category)
        print(transactions_report(selected))
    return 0
