# hireline

The back office of an equipment-hire business: quotes, bookings, check-out and return, invoices and reports.
Python standard library only.

```bash
python -m unittest discover -s tests -t .
python -m hireline --data shop.json seed
python -m hireline --data shop.json quote --depot akl --customer c-ana --start 2030-03-04 --days 3 --item drill:2
python -m hireline --data shop.json serve --port 8080
```

## Layout

| Path | What is in it |
|---|---|
| `hireline/core/` | Money, dates, the clock, errors, the event bus |
| `hireline/domain/` | Plain records: catalogue, customers, depots, bookings, invoices |
| `hireline/storage/` | A document store (optionally backed by a JSON file), codecs and repositories |
| `hireline/services/` | The business rules; one module per use case |
| `hireline/api/` | Request validation, handlers and JSON views; `App.handle` is the only entry point |
| `hireline/app.py` | Wiring: `build_app(store=None, clock=None)` |
| `hireline/cli.py` | The command line, a thin client of `App.handle` |

## Conventions

- **Money** is an `int` number of cents everywhere inside; JSON shows it as a string such as `"12.50"`.
  Percentages round half up to the cent (`core.money.percent_of`).
- **Instants** are timezone-aware UTC datetimes. **Calendar dates** (a hire's start and end, the date something was
  returned, cancelled or invoiced, "today") are always dates *at the depot concerned*: depots have a fixed UTC offset
  and `Depot.local_date(instant)` converts.
- **Hire periods** are half open: `start` is the pick-up day and `end` the day the gear is due back, so
  `days = end - start`. Bringing it back on `end` is on time.
- **Turnaround:** after `end`, units are unavailable for the depot's `turnaround_days` while they are cleaned.
- **Maintenance holds** are different: both their first and last day are included.
- **Price protection:** a confirmed booking keeps the rates, customer tier and tax rate it was confirmed with. Only a
  quote uses today's catalogue.

## Pricing

- A line costs whole weeks at the weekly rate plus the remaining days at the daily rate, where the remainder never
  costs more than one more week. Times the quantity.
- The discount on a line is the larger of the customer's tier discount and the long-hire discount (never both).
- Delivery is never discounted. Tax applies to hire and delivery, and is rounded once per document, not per line.
- A late return costs 150% of the daily rate per unit per day late. Damage charges and late fees are not taxed.

## Cancellation

Only a confirmed booking can be cancelled. With 7 or more days' notice it is free; with 2 to 6 days it costs 25% of
the discounted hire charges; with less, 50%.

## API

| Method and path | What it does |
|---|---|
| `GET /depots`, `GET /skus` | Catalogue |
| `POST /quotes` | Price a hire without booking it |
| `POST /bookings` | Book; 409 if the units are not free |
| `GET /bookings`, `GET /bookings/{id}` | Read bookings |
| `POST /bookings/{id}/checkout` | The customer takes the gear |
| `POST /bookings/{id}/return` | The gear comes back; body `{"damage": [{"sku", "amount"}]}`; answers with the invoice |
| `POST /bookings/{id}/extend` | `{"end": "YYYY-MM-DD"}`: move the due date later |
| `POST /bookings/{id}/cancel` | Cancel; answers with the invoice for any fee |
| `GET /invoices/{id}` | An invoice |
| `GET /reports/revenue?month=YYYY-MM` | Invoiced amounts by category |
| `GET /reports/overdue?depot=ID` | Hires past their due date |

Errors are `{"error": {"code", "message"}}` with 400 (bad input), 404, 409 (conflict) or 422 (not allowed now).
