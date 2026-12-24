# TrackO

Track income and expenses in rupees, see which categories take the biggest share of your spending and set monthly limits. The full app runs locally with Python and SQLite.

**[Try the interactive demo](https://godofdunno.github.io/TrackO/)** · [Run locally](#run-locally)

[![TrackO demo with sample income, expenses, savings and category totals](./preview.png)](https://godofdunno.github.io/TrackO/)

## Explore the dashboard

The demo starts with fictional transactions. Add an expense, set a category budget or filter the transaction list. Reload to reset. Use sample values only.

| Capability | Browser demo | Local app |
| --- | --- | --- |
| Monthly totals, daily chart and budgets | Yes | Yes |
| Add, filter and delete transactions | Yes | Yes |
| Categories | Manual or default | Manual or automatic |
| CSV import and export | No | Yes |
| Storage | Until reload | SQLite in `tracko.db` |

## Run locally

From the repository folder, start the server with Python 3.

~~~sh
python expense_tracker.py
~~~

Open [127.0.0.1:8000](http://127.0.0.1:8000). Choose **Load Sample Data** to explore a month before adding your own entries.

The server has no sign-in screen. Keep it on the loopback address. To use a separate database or port, start it with these options.

~~~sh
python expense_tracker.py --host 127.0.0.1 --port 8001 --db sample.db
~~~

## Import a CSV locally

Select **Import CSV** and choose a file or paste rows. Use positive amounts and specify the transaction type.

~~~csv
date,description,amount,type
2026-12-01,Salary,58000,income
2026-12-02,Apartment,14500,expense
2026-12-03,Groceries,820,expense
~~~

Bank exports with `date,narration,debit,credit` also work. TrackO recognizes common alternatives such as `merchant`, `withdrawal` and `deposit`. Matching rows are skipped on reimport. Use **Export CSV** to download the selected month.

## Tests

~~~sh
python expense_tracker.py --self-test
~~~
