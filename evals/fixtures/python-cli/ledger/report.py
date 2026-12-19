from collections import defaultdict
from collections.abc import Sequence
from decimal import Decimal

from ledger.model import Transaction
from ledger.money import format_money


def summary_report(transactions: Sequence[Transaction]) -> str:
    income = sum((t.amount for t in transactions if t.amount > 0), Decimal(0))
    expenses = sum((t.amount for t in transactions if t.amount < 0), Decimal(0))
    rows = [
        ["Transactions", str(len(transactions))],
        ["Income", format_money(income)],
        ["Expenses", format_money(expenses)],
        ["Net", format_money(income + expenses)],
    ]
    label_width = max(len(row[0]) for row in rows)
    value_width = max(len(row[1]) for row in rows)
    lines = []
    for label, value in rows:
        lines.append(f"{label.ljust(label_width)}  {value.rjust(value_width)}")
    return "\n".join(lines)


def category_report(transactions: Sequence[Transaction]) -> str:
    totals: dict[str, Decimal] = defaultdict(Decimal)
    counts: dict[str, int] = defaultdict(int)
    for t in transactions:
        totals[t.category] += t.amount
        counts[t.category] += 1
    ordered = sorted(totals, key=lambda name: (totals[name], name))
    headers = ["Category", "Count", "Total"]
    rows = [[name, str(counts[name]), format_money(totals[name])] for name in ordered]
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    lines = [
        f"{headers[0].ljust(widths[0])}  {headers[1].rjust(widths[1])}  {headers[2].rjust(widths[2])}",
        f"{'-' * widths[0]}  {'-' * widths[1]}  {'-' * widths[2]}",
    ]
    for row in rows:
        lines.append(f"{row[0].ljust(widths[0])}  {row[1].rjust(widths[1])}  {row[2].rjust(widths[2])}")
    return "\n".join(lines)


def transactions_report(transactions: Sequence[Transaction]) -> str:
    if not transactions:
        return "No matching transactions."
    headers = ["Date", "Description", "Category", "Amount"]
    rows = [[t.date.isoformat(), t.description, t.category, format_money(t.amount)] for t in transactions]
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    header_line = "  ".join(
        [headers[0].ljust(widths[0]), headers[1].ljust(widths[1]), headers[2].ljust(widths[2]), headers[3].rjust(widths[3])]
    )
    rule_line = "  ".join("-" * w for w in widths)
    lines = [header_line, rule_line]
    for row in rows:
        lines.append(
            "  ".join([row[0].ljust(widths[0]), row[1].ljust(widths[1]), row[2].ljust(widths[2]), row[3].rjust(widths[3])])
        )
    total = sum((t.amount for t in transactions), Decimal(0))
    lines.append(f"{len(transactions)} transaction(s), total {format_money(total)}")
    return "\n".join(lines)
