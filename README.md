# TrackO

Track income and expenses in rupees, see which categories take the biggest share of your spending and set monthly limits. The full app runs locally with Python and SQLite.

**[Try the interactive demo](https://godofdunno.github.io/TrackO/)** · [Run locally](#run-locally)

[![TrackO demo with sample income, expenses, savings and category totals](./preview.png)](https://godofdunno.github.io/TrackO/)

## Explore the dashboard

The demo starts with fictional transactions. Use sample values only. Reload to reset the demo.

1. Toggle **Running total** and **Daily** to see how spending builds up. Hover over the chart to inspect a date.
2. Choose **Set budget** and select a category. Expand **Budgets & insights** to see what is left. Each limit applies across months.
3. Filter transactions by category and type, search by description, payment method or date, and sort by amount or date.
4. Use the pencil to correct a transaction without deleting it. Changing its date can move it to a different month.

Use the moon or sun button to switch themes. Only the theme preference persists in the demo.

| Capability | Browser demo | Local app |
| --- | --- | --- |
| Monthly totals, daily chart and budgets | Yes | Yes |
| Add, edit, filter and delete transactions | Yes | Yes |
| Categories | Manual or default | Manual or automatic |
| CSV import and export | No | Yes |
| Storage | Until reload | SQLite in `tracko.db` |

## Run locally

From the repository folder, start the server with Python 3.

~~~sh
python expense_tracker.py
~~~

Open [127.0.0.1:8000](http://127.0.0.1:8000). Use **Add entry** for a new transaction. **CSV & data → Load sample data** adds fictional records for the selected and previous months. Try it with a separate database to keep sample entries out of your own records.

The server has no sign-in screen. Keep it on the loopback address. To use a separate database or port, start it with these options.

~~~sh
python expense_tracker.py --host 127.0.0.1 --port 8001 --db sample.db
~~~

## Import a CSV locally

Open **CSV & data**, choose a file or paste rows, then select **Import CSV**. Use positive amounts and specify the transaction type.

~~~csv
date,description,amount,type
2026-12-01,Salary,58000,income
2026-12-02,Apartment,14500,expense
2026-12-03,Groceries,820,expense
~~~

Bank exports with `date,narration,debit,credit` also work. TrackO recognizes common alternatives such as `merchant`, `withdrawal` and `deposit`. Matching rows are skipped on reimport. The export button downloads the entire selected month, including rows outside the current filters. Editing an imported entry preserves its original import fingerprint so importing the same source again skips the original row.

## Tests

~~~sh
python expense_tracker.py --self-test
~~~
