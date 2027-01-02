"""The command line: every command is one request to the application."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from hireline.app import App, build_app
from hireline.core.clock import Clock
from hireline.seed import seed
from hireline.server import make_server
from hireline.storage.store import FileStore


def _item(text: str) -> dict[str, Any]:
    sku, _, quantity = text.partition(":")
    if quantity and not quantity.isdigit():
        raise argparse.ArgumentTypeError("use SKU or SKU:QUANTITY")
    return {"sku": sku, "quantity": int(quantity or 1)}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hireline")
    parser.add_argument("--data", required=True, help="the JSON data file")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("seed", help="load the example data")
    for name in ("quote", "book"):
        command = commands.add_parser(name)
        command.add_argument("--depot", required=True)
        command.add_argument("--customer", required=True)
        command.add_argument("--start", required=True)
        command.add_argument("--days", required=True, type=int)
        command.add_argument("--item", required=True, action="append", type=_item)
        command.add_argument("--delivery", action="store_true")
    for name in ("checkout", "return", "cancel"):
        commands.add_parser(name).add_argument("booking")
    extend = commands.add_parser("extend")
    extend.add_argument("booking")
    extend.add_argument("--end", required=True)
    commands.add_parser("overdue").add_argument("--depot", required=True)
    commands.add_parser("revenue").add_argument("--month", required=True)
    commands.add_parser("serve").add_argument("--port", type=int, default=8080)
    return parser


def _request(args: argparse.Namespace) -> tuple[str, str, Any]:
    if args.command in ("quote", "book"):
        body = {
            "depot": args.depot,
            "customer": args.customer,
            "start": args.start,
            "days": args.days,
            "items": args.item,
            "delivery": args.delivery,
        }
        return "POST", "/quotes" if args.command == "quote" else "/bookings", body
    if args.command in ("checkout", "return", "cancel"):
        return "POST", f"/bookings/{args.booking}/{args.command}", None
    if args.command == "extend":
        return "POST", f"/bookings/{args.booking}/extend", {"end": args.end}
    if args.command == "overdue":
        return "GET", f"/reports/overdue?depot={args.depot}", None
    return "GET", f"/reports/revenue?month={args.month}", None


def main(argv: list[str] | None = None, *, clock: Clock | None = None) -> int:
    args = _parser().parse_args(argv)
    app: App = build_app(FileStore(Path(args.data)), clock)
    if args.command == "seed":
        seed(app.services.repos)
        return 0
    if args.command == "serve":
        make_server(app, args.port).serve_forever()
        return 0
    status, payload = app.handle(*_request(args))
    if status >= 400:
        print(f"error: {payload['error']['message']}", file=sys.stderr)
        return 1
    print(json.dumps(payload, indent=2))
    return 0
