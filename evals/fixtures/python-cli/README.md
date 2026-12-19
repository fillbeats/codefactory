# ledger

A command-line tool for CSV bank statements. Python standard library only.

```bash
python -m ledger summary tests/data/sample.csv
python -m ledger by-category tests/data/sample.csv
python -m ledger filter tests/data/sample.csv --from 2024-03-01 --to 2024-03-31
python -m unittest discover -s tests -t .     # run the tests
```

## Input

A CSV file with a header row and the columns `date` (YYYY-MM-DD), `description`, `category` and `amount`. Amounts
are decimals; income is positive and spending negative. A leading `$` and thousands separators are accepted
(`"$1,200.00"`).

## Commands

| Command | Prints |
|---|---|
| `summary FILE` | number of transactions, income, expenses and net |
| `by-category FILE` | count and total per category, largest spending first |
| `filter FILE [--from DATE] [--to DATE] [--category NAME]` | matching transactions; both dates are inclusive |

## Layout

- `ledger/cli.py`: argument parsing; `main(argv)` returns the exit code.
- `ledger/parse.py`: reads the CSV into `Transaction` objects.
- `ledger/model.py`: the `Transaction` type.
- `ledger/money.py`: decimal formatting.
- `ledger/filters.py`: selecting transactions.
- `ledger/report.py`: the text reports.
- `tests/`: `unittest` tests; `tests/data/sample.csv` is the sample statement.
