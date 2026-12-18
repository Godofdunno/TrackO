# TrackO

TrackO is a lightweight personal expense tracker that runs locally in your browser. It uses Python's standard library and SQLite, so no third-party packages or external services are required.

## Features

- Record income and expenses with automatic or manual categories and payment methods.
- Review monthly income, spending, savings, category breakdowns, daily spending, and insights.
- Set category budgets and see when spending approaches or exceeds a limit.
- Search and filter transactions, and delete entries.
- Import bank or transaction CSV files with duplicate detection; export transactions to CSV.
- Load sample transactions and budgets to explore the dashboard.

## Run

Install Python, then start TrackO from the repository directory:

```powershell
python expense_tracker.py
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000) in your browser. The app creates `tracko.db` in the current directory to store transactions and budgets.

Optional command-line arguments:

```powershell
python expense_tracker.py --host 127.0.0.1 --port 8000 --db tracko.db
```

By default, TrackO listens only on your local machine. The server does not include authentication; avoid binding it to a network-accessible address unless you have provided appropriate protection.

## CSV import

Import accepts CSV files with either `date,description,amount,type` columns or `date,narration,debit,credit` columns. It also recognizes common alternatives such as `transaction date`, `merchant`, `value`, `withdrawal`, and `deposit`. Dates can use `YYYY-MM-DD` or several common day/month formats. Re-imported matching rows are skipped.

## Tests

Run the built-in tests with:

```powershell
python expense_tracker.py --self-test
```