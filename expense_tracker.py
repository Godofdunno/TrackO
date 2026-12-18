import argparse
import calendar
import csv
import hashlib
import io
import json
import os
import re
import sqlite3
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import date, datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CATEGORIES = [
    "Food & Dining",
    "Groceries",
    "Transport",
    "Bills & Rent",
    "Shopping",
    "Entertainment",
    "Health",
    "Education",
    "Income",
    "Other",
]

PAYMENT_MODES = ["UPI", "Card", "Bank", "Cash"]

KEYWORD_RULES = [
    ("Income", (
        "salary", "payroll", "freelance", "stipend", "bonus", "dividend",
        "interest credit", "refund", "cashback", "reimbursement", "client payment",
    )),
    ("Food & Dining", (
        "swiggy", "zomato", "starbucks", "cafe", "coffee", "tea", "chai",
        "restaurant", "pizza", "domino", "mcdonald", "kfc", "burger",
        "biryani", "bakery", "dining", "food", "canteen",
    )),
    ("Groceries", (
        "blinkit", "zepto", "instamart", "bigbasket", "dmart", "reliance fresh",
        "supermarket", "grocery", "groceries", "vegetables", "fruits", "milk",
        "dairy", "kirana", "mart",
    )),
    ("Transport", (
        "uber", "ola", "rapido", "metro", "irctc", "petrol", "diesel", "fuel",
        "hpcl", "bpcl", "iocl", "fastag", "toll", "parking", "auto", "cab",
        "flight", "indigo", "train", "bus", "redbus",
    )),
    ("Bills & Rent", (
        "rent", "electricity", "water bill", "gas bill", "broadband", "wifi",
        "airtel", "jio", "vi ", "vodafone", "recharge", "mobile bill", "dth",
        "insurance", "emi", "maintenance", "utility", "bescom", "upcl",
    )),
    ("Shopping", (
        "amazon", "flipkart", "myntra", "ajio", "nykaa", "meesho", "decathlon",
        "zara", "h&m", "croma", "mall", "store", "clothing", "shoes", "electronics",
    )),
    ("Entertainment", (
        "netflix", "spotify", "prime video", "hotstar", "youtube premium",
        "bookmyshow", "pvr", "inox", "cinema", "movie", "concert", "steam",
        "playstation", "game", "gaming",
    )),
    ("Health", (
        "pharmacy", "apollo", "1mg", "pharmeasy", "netmeds", "medplus",
        "hospital", "clinic", "doctor", "dentist", "lab", "gym", "cult.fit",
        "fitness", "medicine",
    )),
    ("Education", (
        "udemy", "coursera", "edx", "book", "books", "tuition", "college",
        "university", "exam", "course", "coaching", "stationery",
    )),
]

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MONTH_RE = re.compile(r"^\d{4}-\d{2}$")


def guess_category(desc, tx_type="expense"):
    if tx_type == "income":
        return "Income"
    text = f" {desc.lower().strip()} "
    for cat, words in KEYWORD_RULES:
        if cat == "Income":
            continue
        for w in words:
            if w in text:
                return cat
    return "Other"


def parse_date(raw):
    s = raw.strip()
    if DATE_RE.match(s):
        datetime.strptime(s, "%Y-%m-%d")
        return s
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d", "%d %b %Y", "%d %B %Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    raise ValueError(f"Invalid date: {raw!r}. Use YYYY-MM-DD.")


def parse_amount(raw):
    if isinstance(raw, (int, float)):
        val = float(raw)
    else:
        s = re.sub(r"[₹$,\s]", "", str(raw).strip())
        s = re.sub(r"(?i)^(rs\.?|inr)", "", s)
        if not s:
            raise ValueError("Amount is required.")
        val = float(s)
    if val <= 0:
        raise ValueError("Amount must be positive.")
    return round(val, 2)


def row_hash(tx_date, desc, amount, tx_type):
    # Used to skip duplicate rows when re-importing the same bank CSV
    raw = f"{tx_date}|{desc.strip().lower()}|{amount:.2f}|{tx_type}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def prev_month(ym):
    y, m = map(int, ym.split("-"))
    if m == 1:
        return f"{y - 1:04d}-12"
    return f"{y:04d}-{m - 1:02d}"


def this_month():
    return date.today().strftime("%Y-%m")


def parse_csv_rows(csv_text):
    text = csv_text.strip()
    if not text:
        return [], ["CSV is empty."]

    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        return [], ["Missing CSV headers."]

    cols = {h.strip().lower(): h for h in reader.fieldnames if h}

    def get_col(row, names):
        for n in names:
            if n in cols:
                v = row.get(cols[n])
                if v is not None and str(v).strip() != "":
                    return str(v).strip()
        return ""

    items = []
    errors = []

    for idx, row in enumerate(reader, start=2):
        if not any(str(v or "").strip() for v in row.values()):
            continue
        try:
            raw_date = get_col(row, ("date", "tx_date", "txn date", "transaction date", "value date"))
            desc = get_col(row, ("description", "narration", "merchant", "particulars", "title", "note"))
            raw_amt = get_col(row, ("amount", "value", "txn amount"))
            raw_dr = get_col(row, ("debit", "withdrawal", "dr"))
            raw_cr = get_col(row, ("credit", "deposit", "cr"))
            raw_type = get_col(row, ("type", "tx_type", "dr/cr")).lower()
            raw_cat = get_col(row, ("category",))
            raw_mode = get_col(row, ("payment_mode", "mode", "method"))

            if not raw_date or not desc:
                raise ValueError("Missing date or description.")

            tx_date = parse_date(raw_date)

            if raw_amt:
                cleaned = re.sub(r"[₹$,\s]", "", raw_amt)
                signed = float(re.sub(r"(?i)^(rs\.?|inr)", "", cleaned))
                if signed == 0:
                    raise ValueError("Amount is zero.")
                if raw_type in ("income", "credit", "cr"):
                    tx_type = "income"
                elif raw_type in ("expense", "debit", "dr"):
                    tx_type = "expense"
                elif signed < 0:
                    tx_type = "expense"
                else:
                    tx_type = "income" if any(k in desc.lower() for k in KEYWORD_RULES[0][1]) else "expense"
                amount = round(abs(signed), 2)
            elif raw_cr and not raw_dr:
                tx_type = "income"
                amount = parse_amount(raw_cr)
            elif raw_dr:
                tx_type = "expense"
                amount = parse_amount(raw_dr)
            else:
                raise ValueError("No amount/debit/credit value found.")

            cat = raw_cat if raw_cat in CATEGORIES else guess_category(desc, tx_type)
            mode = raw_mode if raw_mode in PAYMENT_MODES else "UPI"

            items.append({
                "tx_date": tx_date,
                "description": desc[:140],
                "amount": amount,
                "tx_type": tx_type,
                "category": cat,
                "payment_mode": mode,
            })
        except Exception as err:
            errors.append(f"Row {idx}: {err}")

    return items, errors


class TrackODB:
    def __init__(self, db_path):
        self.db_path = db_path
        self.lock = threading.Lock()
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._setup()

    def _setup(self):
        with self.lock, self.conn:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS transactions (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    tx_date      TEXT NOT NULL,
                    description  TEXT NOT NULL,
                    amount       REAL NOT NULL CHECK (amount > 0),
                    tx_type      TEXT NOT NULL CHECK (tx_type IN ('expense', 'income')),
                    category     TEXT NOT NULL,
                    payment_mode TEXT NOT NULL DEFAULT 'UPI',
                    fingerprint  TEXT UNIQUE,
                    created_at   TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_tx_date ON transactions(tx_date);
                CREATE INDEX IF NOT EXISTS idx_tx_cat ON transactions(category);

                CREATE TABLE IF NOT EXISTS budgets (
                    category      TEXT PRIMARY KEY,
                    monthly_limit REAL NOT NULL CHECK (monthly_limit > 0)
                );
                """
            )

    def close(self):
        with self.lock:
            self.conn.close()

    def add_tx(self, tx_date, description, amount, tx_type="expense", category="", payment_mode="UPI", dedupe=False):
        clean_date = parse_date(tx_date)
        desc = description.strip()
        if not desc:
            raise ValueError("Description is required.")
        amt = parse_amount(amount)
        ttype = tx_type.strip().lower()
        if ttype not in ("expense", "income"):
            raise ValueError("Type must be expense or income.")

        cat = category.strip()
        if not cat or cat.lower() == "auto":
            cat = guess_category(desc, ttype)
        elif cat not in CATEGORIES:
            raise ValueError(f"Unknown category: {cat}")

        mode = payment_mode.strip() if payment_mode else "UPI"
        if mode not in PAYMENT_MODES:
            mode = "UPI"

        fp = row_hash(clean_date, desc, amt, ttype) if dedupe else None
        created = datetime.now(timezone.utc).isoformat(timespec="seconds")

        with self.lock, self.conn:
            try:
                cur = self.conn.execute(
                    """
                    INSERT INTO transactions
                        (tx_date, description, amount, tx_type, category, payment_mode, fingerprint, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (clean_date, desc[:140], amt, ttype, cat, mode, fp, created),
                )
            except sqlite3.IntegrityError:
                return None

            row = self.conn.execute("SELECT * FROM transactions WHERE id = ?", (cur.lastrowid,)).fetchone()
            return dict(row)

    def import_csv(self, csv_text):
        rows, errors = parse_csv_rows(csv_text)
        imported = 0
        skipped = 0
        for item in rows:
            saved = self.add_tx(
                item["tx_date"],
                item["description"],
                item["amount"],
                item["tx_type"],
                item["category"],
                item["payment_mode"],
                dedupe=True,
            )
            if saved is None:
                skipped += 1
            else:
                imported += 1
        return {"imported": imported, "skipped": skipped, "errors": errors[:10]}

    def delete_tx(self, tx_id):
        with self.lock, self.conn:
            cur = self.conn.execute("DELETE FROM transactions WHERE id = ?", (tx_id,))
            return cur.rowcount > 0

    def list_tx(self, month=None, category=None, query=None, limit=200):
        where = []
        params = []

        if month and MONTH_RE.match(month):
            where.append("tx_date LIKE ?")
            params.append(f"{month}-%")
        if category and category != "All":
            where.append("category = ?")
            params.append(category)
        if query and query.strip():
            where.append("(LOWER(description) LIKE ? OR LOWER(category) LIKE ?)")
            q = f"%{query.strip().lower()}%"
            params.extend([q, q])

        clause = f"WHERE {' AND '.join(where)}" if where else ""
        sql = f"""
            SELECT id, tx_date, description, amount, tx_type, category, payment_mode, created_at
            FROM transactions
            {clause}
            ORDER BY tx_date DESC, id DESC
            LIMIT ?
        """
        params.append(limit)

        with self.lock:
            rows = self.conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    def set_budget(self, category, monthly_limit):
        if category not in CATEGORIES or category == "Income":
            raise ValueError(f"Invalid budget category: {category}")
        limit_val = parse_amount(monthly_limit)
        with self.lock, self.conn:
            self.conn.execute(
                """
                INSERT INTO budgets (category, monthly_limit)
                VALUES (?, ?)
                ON CONFLICT(category) DO UPDATE SET monthly_limit = excluded.monthly_limit
                """,
                (category, limit_val),
            )
        return {"category": category, "monthly_limit": limit_val}

    def get_budgets(self):
        with self.lock:
            rows = self.conn.execute("SELECT category, monthly_limit FROM budgets").fetchall()
            return {r["category"]: float(r["monthly_limit"]) for r in rows}

    def get_summary(self, month):
        if not MONTH_RE.match(month):
            month = this_month()

        last_m = prev_month(month)
        budgets = self.get_budgets()

        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM transactions WHERE tx_date LIKE ? ORDER BY tx_date ASC",
                (f"{month}-%",),
            ).fetchall()
            prev_rows = self.conn.execute(
                "SELECT amount, tx_type FROM transactions WHERE tx_date LIKE ?",
                (f"{last_m}-%",),
            ).fetchall()

        income = round(sum(r["amount"] for r in rows if r["tx_type"] == "income"), 2)
        expense = round(sum(r["amount"] for r in rows if r["tx_type"] == "expense"), 2)
        savings = round(income - expense, 2)
        rate = round((savings / income) * 100, 1) if income > 0 else 0.0
        prev_expense = round(sum(r["amount"] for r in prev_rows if r["tx_type"] == "expense"), 2)

        by_cat = defaultdict(float)
        by_merchant = defaultdict(list)
        by_day = defaultdict(float)

        for r in rows:
            if r["tx_type"] == "expense":
                by_cat[r["category"]] += float(r["amount"])
                day = int(r["tx_date"].split("-")[2])
                by_day[day] += float(r["amount"])
                by_merchant[r["description"].strip()].append(float(r["amount"]))

        breakdown = []
        for cat, spent in sorted(by_cat.items(), key=lambda x: x[1], reverse=True):
            cap = budgets.get(cat)
            share = round((spent / expense) * 100, 1) if expense > 0 else 0.0
            cap_pct = round((spent / cap) * 100, 1) if cap else None
            breakdown.append({
                "category": cat,
                "spent": round(spent, 2),
                "share_pct": share,
                "budget": cap,
                "budget_pct": cap_pct,
            })

        for cat, cap in sorted(budgets.items()):
            if cat not in by_cat:
                breakdown.append({
                    "category": cat,
                    "spent": 0.0,
                    "share_pct": 0.0,
                    "budget": cap,
                    "budget_pct": 0.0,
                })

        y, m = map(int, month.split("-"))
        total_days = calendar.monthrange(y, m)[1]
        daily = [{"day": d, "amount": round(by_day.get(d, 0.0), 2)} for d in range(1, total_days + 1)]

        insights = []

        if income > 0:
            if rate >= 30:
                insights.append({
                    "level": "good",
                    "title": f"Strong savings rate ({rate:.1f}%)",
                    "detail": f"Saved ₹{savings:,.0f} out of ₹{income:,.0f} this month.",
                })
            elif rate >= 10:
                insights.append({
                    "level": "info",
                    "title": f"Savings rate is {rate:.1f}%",
                    "detail": f"You have ₹{savings:,.0f} left after expenses.",
                })
            else:
                insights.append({
                    "level": "warn",
                    "title": "Low savings this month",
                    "detail": f"Spent ₹{expense:,.0f} against ₹{income:,.0f} income.",
                })

        for c in breakdown:
            if c["budget"] and c["spent"] > c["budget"]:
                diff = c["spent"] - c["budget"]
                insights.append({
                    "level": "alert",
                    "title": f"Over budget in {c['category']}",
                    "detail": f"Spent ₹{c['spent']:,.0f} (limit ₹{c['budget']:,.0f}, over by ₹{diff:,.0f}).",
                })
            elif c["budget"] and c["budget_pct"] is not None and c["budget_pct"] >= 80:
                left = c["budget"] - c["spent"]
                insights.append({
                    "level": "warn",
                    "title": f"{c['category']} at {c['budget_pct']:.0f}% of budget",
                    "detail": f"₹{left:,.0f} remaining out of ₹{c['budget']:,.0f}.",
                })

        if prev_expense > 0 and expense > 0:
            delta = expense - prev_expense
            pct = (delta / prev_expense) * 100
            word = "up" if delta > 0 else "down"
            insights.append({
                "level": "warn" if pct > 15 else ("good" if pct < -5 else "info"),
                "title": f"Spending {word} {abs(pct):.1f}% vs {last_m}",
                "detail": f"₹{expense:,.0f} this month vs ₹{prev_expense:,.0f} last month.",
            })

        if by_cat:
            top_cat, top_amt = max(by_cat.items(), key=lambda x: x[1])
            pct = (top_amt / expense) * 100 if expense > 0 else 0
            insights.append({
                "level": "info",
                "title": f"Top category: {top_cat} ({pct:.0f}%)",
                "detail": f"₹{top_amt:,.0f} spent on {top_cat} so far.",
            })

        repeats = [(k, len(v), sum(v)) for k, v in by_merchant.items() if len(v) >= 2]
        if repeats:
            repeats.sort(key=lambda x: x[2], reverse=True)
            name, count, total = repeats[0]
            insights.append({
                "level": "info",
                "title": f"Frequent spend: {name} ({count}x)",
                "detail": f"Total ₹{total:,.0f} across {count} payments (avg ₹{total / count:,.0f}).",
            })

        if expense > 0:
            today = date.today()
            elapsed = today.day if month == this_month() else max(by_day.keys())
            elapsed = max(elapsed, 1)
            per_day = expense / elapsed
            proj = per_day * total_days
            insights.append({
                "level": "info",
                "title": f"Avg spend: ₹{per_day:,.0f}/day",
                "detail": f"On track for roughly ₹{proj:,.0f} by end of {month}.",
            })

        return {
            "month": month,
            "previous_month": last_m,
            "total_income": income,
            "total_expense": expense,
            "net_savings": savings,
            "savings_rate": rate,
            "transaction_count": len(rows),
            "category_breakdown": breakdown,
            "daily_series": daily,
            "insights": insights[:6],
            "budgets": budgets,
        }

    def export_csv(self, month=None):
        rows = self.list_tx(month=month, limit=5000)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["date", "description", "category", "type", "payment_mode", "amount"])
        for r in rows:
            w.writerow([r["tx_date"], r["description"], r["category"], r["tx_type"], r["payment_mode"], f"{r['amount']:.2f}"])
        return buf.getvalue()

    def load_sample_data(self, month=None):
        target = month if (month and MONTH_RE.match(month)) else this_month()
        prev = prev_month(target)

        samples = [
            (f"{target}-01", "Monthly Salary Credit", 55000, "income", "Income", "Bank"),
            (f"{target}-02", "House Rent Transfer", 14000, "expense", "Bills & Rent", "Bank"),
            (f"{target}-03", "JioFiber Broadband Bill", 999, "expense", "Bills & Rent", "UPI"),
            (f"{target}-04", "Blinkit Groceries", 1450, "expense", "Groceries", "UPI"),
            (f"{target}-05", "Swiggy Dinner Order", 420, "expense", "Food & Dining", "UPI"),
            (f"{target}-06", "Uber Auto to Office", 185, "expense", "Transport", "UPI"),
            (f"{target}-07", "Netflix Monthly Plan", 499, "expense", "Entertainment", "Card"),
            (f"{target}-08", "Swiggy Dinner Order", 390, "expense", "Food & Dining", "UPI"),
            (f"{target}-09", "HPCL Petrol Refill", 1600, "expense", "Transport", "UPI"),
            (f"{target}-10", "Amazon Desk Lamp", 1299, "expense", "Shopping", "Card"),
            (f"{target}-11", "DMart Monthly Groceries", 2850, "expense", "Groceries", "UPI"),
            (f"{target}-12", "Zomato Weekend Pizza", 680, "expense", "Food & Dining", "UPI"),
            (f"{target}-13", "Apollo Pharmacy Medicines", 540, "expense", "Health", "UPI"),
            (f"{target}-14", "Udemy Python Course", 499, "expense", "Education", "Card"),
            (f"{target}-15", "Freelance UI Fix Payout", 6500, "income", "Income", "Bank"),
            (f"{target}-16", "Swiggy Dinner Order", 460, "expense", "Food & Dining", "UPI"),
            (f"{target}-17", "BookMyShow PVR Movie", 720, "expense", "Entertainment", "UPI"),
            (f"{target}-18", "Myntra Cotton T-Shirts", 1899, "expense", "Shopping", "Card"),
            (f"{prev}-01", "Monthly Salary Credit", 55000, "income", "Income", "Bank"),
            (f"{prev}-02", "House Rent Transfer", 14000, "expense", "Bills & Rent", "Bank"),
            (f"{prev}-04", "JioFiber Broadband Bill", 999, "expense", "Bills & Rent", "UPI"),
            (f"{prev}-06", "DMart Monthly Groceries", 3100, "expense", "Groceries", "UPI"),
            (f"{prev}-09", "Swiggy Dinner Order", 520, "expense", "Food & Dining", "UPI"),
            (f"{prev}-12", "HPCL Petrol Refill", 1400, "expense", "Transport", "UPI"),
            (f"{prev}-15", "Netflix Monthly Plan", 499, "expense", "Entertainment", "Card"),
            (f"{prev}-19", "Flipkart Headphones", 2499, "expense", "Shopping", "Card"),
        ]

        added = 0
        for d, desc, amt, ttype, cat, mode in samples:
            if self.add_tx(d, desc, amt, ttype, cat, mode, dedupe=True):
                added += 1

        caps = {
            "Food & Dining": 2000,
            "Groceries": 5000,
            "Transport": 2500,
            "Bills & Rent": 16000,
            "Shopping": 3000,
            "Entertainment": 1500,
        }
        for cat, cap in caps.items():
            self.set_budget(cat, cap)

        return {"added": added, "month": target}


HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>TrackO - Expense Tracker</title>
  <style>
    :root {
      --bg: #f6f8fb;
      --card: #ffffff;
      --text: #0f172a;
      --muted: #64748b;
      --line: #e2e8f0;
      --accent: #0f766e;
      --green: #15803d;
      --red: #be123c;
      --amber: #b45309;
      --blue: #0369a1;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
    }
    .container { max-width: 1120px; margin: 0 auto; padding: 20px 16px 48px; }
    header {
      display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
      gap: 12px; margin-bottom: 18px;
    }
    .title h1 { margin: 0; font-size: 1.5rem; letter-spacing: -0.02em; }
    .title p { margin: 2px 0 0; font-size: 0.88rem; color: var(--muted); }
    .actions { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }

    input, select, textarea, button {
      font: inherit; border-radius: 9px; border: 1px solid var(--line);
      padding: 8px 11px; background: var(--card); color: var(--text);
    }
    button { cursor: pointer; font-weight: 600; border: none; }
    button:hover { opacity: 0.9; }
    .btn-main { background: var(--accent); color: #fff; }
    .btn-light { background: var(--card); border: 1px solid var(--line); }
    .btn-del { background: #fee2e2; color: var(--red); padding: 4px 9px; font-size: 0.82rem; }

    .kpis {
      display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
      gap: 12px; margin-bottom: 16px;
    }
    .card {
      background: var(--card); border: 1px solid var(--line);
      border-radius: 12px; padding: 15px 17px;
    }
    .kpi-label { font-size: 0.78rem; color: var(--muted); font-weight: 600; text-transform: uppercase; }
    .kpi-num { font-size: 1.6rem; font-weight: 700; margin-top: 4px; }
    .kpi-note { font-size: 0.8rem; color: var(--muted); margin-top: 2px; }
    .inc { color: var(--green); }
    .exp { color: var(--red); }

    .two-col { display: grid; grid-template-columns: 1.15fr 1fr; gap: 14px; margin-bottom: 16px; }
    @media (max-width: 820px) { .two-col { grid-template-columns: 1fr; } }

    h2 { margin: 0 0 12px; font-size: 1rem; display: flex; justify-content: space-between; align-items: center; }

    .insights { display: grid; gap: 9px; }
    .insight { border-radius: 9px; padding: 9px 12px; font-size: 0.87rem; border-left: 4px solid transparent; }
    .insight strong { display: block; margin-bottom: 1px; }
    .insight.good { background: #dcfce7; border-color: var(--green); }
    .insight.warn { background: #fef3c7; border-color: var(--amber); }
    .insight.alert { background: #ffe4e6; border-color: var(--red); }
    .insight.info { background: #e0f2fe; border-color: var(--blue); }

    .cat-item { margin-bottom: 11px; }
    .cat-top { display: flex; justify-content: space-between; font-size: 0.86rem; margin-bottom: 4px; }
    .track { height: 8px; background: #e2e8f0; border-radius: 99px; overflow: hidden; }
    .fill { height: 100%; border-radius: 99px; background: var(--accent); }
    .fill.warn { background: #d97706; }
    .fill.over { background: var(--red); }

    .form-row { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 9px; }
    .form-row .wide { grid-column: span 2; }
    @media (max-width: 600px) { .form-row .wide { grid-column: span 1; } }

    .tabs { display: flex; gap: 8px; margin-bottom: 12px; }
    .tab { background: #f1f5f9; color: var(--muted); padding: 6px 12px; font-size: 0.86rem; }
    .tab.active { background: var(--accent); color: #fff; }
    .hide { display: none; }

    table { width: 100%; border-collapse: collapse; font-size: 0.89rem; }
    th, td { text-align: left; padding: 9px 7px; border-bottom: 1px solid var(--line); }
    th { font-size: 0.76rem; text-transform: uppercase; color: var(--muted); }
    td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; }
    .tag {
      display: inline-block; padding: 2px 8px; border-radius: 99px;
      font-size: 0.76rem; font-weight: 600; background: #f1f5f9; color: #334155;
    }
    .msg { font-size: 0.84rem; margin-top: 8px; color: var(--accent); font-weight: 600; }
    .empty { color: var(--muted); font-size: 0.88rem; padding: 10px 0; }
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div class="title">
        <h1>TrackO</h1>
        <p>Personal expense tracker and monthly insights</p>
      </div>
      <div class="actions">
        <input type="month" id="monthPicker" />
        <button class="btn-light" id="seedBtn">Load Sample Data</button>
        <button class="btn-light" id="exportBtn">Export CSV</button>
      </div>
    </header>

    <div class="kpis">
      <div class="card">
        <div class="kpi-label">Income</div>
        <div class="kpi-num inc" id="kpiIncome">₹0</div>
        <div class="kpi-note" id="kpiCount">0 entries</div>
      </div>
      <div class="card">
        <div class="kpi-label">Spent</div>
        <div class="kpi-num exp" id="kpiExpense">₹0</div>
        <div class="kpi-note" id="kpiMonth">Selected month</div>
      </div>
      <div class="card">
        <div class="kpi-label">Net Savings</div>
        <div class="kpi-num" id="kpiSavings">₹0</div>
        <div class="kpi-note">Income - Expenses</div>
      </div>
      <div class="card">
        <div class="kpi-label">Savings Rate</div>
        <div class="kpi-num" id="kpiRate">0%</div>
        <div class="kpi-note">Share of income saved</div>
      </div>
    </div>

    <div class="two-col">
      <div class="card">
        <h2>Insights</h2>
        <div id="insightsBox" class="insights">
          <div class="empty">Add a few entries or click "Load Sample Data" to see insights.</div>
        </div>
      </div>
      <div class="card">
        <h2>Categories &amp; Budgets</h2>
        <div id="catBox"><div class="empty">No expenses for this month yet.</div></div>
      </div>
    </div>

    <div class="card" style="margin-bottom: 16px;">
      <h2>Daily Spend</h2>
      <div id="dailyChart" style="overflow-x:auto;"></div>
    </div>

    <div class="card" style="margin-bottom: 16px;">
      <div class="tabs">
        <button class="tab active" data-tab="addTab">+ Add Entry</button>
        <button class="tab" data-tab="csvTab">Import CSV</button>
        <button class="tab" data-tab="budgetTab">Budgets</button>
      </div>

      <div id="addTab">
        <form id="txForm" class="form-row">
          <input type="date" id="txDate" required />
          <input type="text" id="txDesc" class="wide" placeholder="Description (e.g. Swiggy, Rent, Salary)" required />
          <input type="number" id="txAmount" step="0.01" min="0.01" placeholder="Amount (₹)" required />
          <select id="txType">
            <option value="expense">Expense</option>
            <option value="income">Income</option>
          </select>
          <select id="txCategory">
            <option value="Auto">Auto-Categorize</option>
            <option>Food &amp; Dining</option>
            <option>Groceries</option>
            <option>Transport</option>
            <option>Bills &amp; Rent</option>
            <option>Shopping</option>
            <option>Entertainment</option>
            <option>Health</option>
            <option>Education</option>
            <option>Income</option>
            <option>Other</option>
          </select>
          <select id="txMode">
            <option>UPI</option>
            <option>Card</option>
            <option>Bank</option>
            <option>Cash</option>
          </select>
          <button type="submit" class="btn-main">Save</button>
        </form>
        <div id="txMsg" class="msg"></div>
      </div>

      <div id="csvTab" class="hide">
        <p style="margin: 0 0 9px; font-size: 0.86rem; color: var(--muted);">
          Upload a .csv file or paste rows (<code>date,description,amount,type</code> or <code>date,narration,debit,credit</code>). Duplicate rows are skipped.
        </p>
        <div style="display:flex; gap:8px; flex-wrap:wrap; margin-bottom:9px;">
          <input type="file" id="csvFile" accept=".csv,text/csv" />
          <button type="button" class="btn-light" id="sampleCsvBtn">Fill Sample CSV</button>
        </div>
        <textarea id="csvText" rows="5" style="width:100%; margin-bottom:9px;" placeholder="date,description,amount,type&#10;2026-12-10,Swiggy Lunch,340,expense"></textarea>
        <button type="button" class="btn-main" id="importBtn">Import CSV</button>
        <div id="csvMsg" class="msg"></div>
      </div>

      <div id="budgetTab" class="hide">
        <form id="budgetForm" class="form-row">
          <select id="budgetCat">
            <option>Food &amp; Dining</option>
            <option>Groceries</option>
            <option>Transport</option>
            <option>Bills &amp; Rent</option>
            <option>Shopping</option>
            <option>Entertainment</option>
            <option>Health</option>
            <option>Education</option>
            <option>Other</option>
          </select>
          <input type="number" id="budgetLimit" step="1" min="1" placeholder="Monthly Limit (₹)" required />
          <button type="submit" class="btn-main">Save Budget</button>
        </form>
        <div id="budgetMsg" class="msg"></div>
      </div>
    </div>

    <div class="card">
      <h2>
        <span>Transactions</span>
        <span style="display:flex; gap:8px; flex-wrap:wrap;">
          <input type="search" id="searchBox" placeholder="Search..." />
          <select id="catFilter">
            <option value="All">All Categories</option>
            <option>Food &amp; Dining</option>
            <option>Groceries</option>
            <option>Transport</option>
            <option>Bills &amp; Rent</option>
            <option>Shopping</option>
            <option>Entertainment</option>
            <option>Health</option>
            <option>Education</option>
            <option>Income</option>
            <option>Other</option>
          </select>
        </span>
      </h2>
      <div style="overflow-x:auto;">
        <table>
          <thead>
            <tr>
              <th>Date</th>
              <th>Description</th>
              <th>Category</th>
              <th>Mode</th>
              <th class="num">Amount</th>
              <th class="num"></th>
            </tr>
          </thead>
          <tbody id="txBody"></tbody>
        </table>
      </div>
    </div>
  </div>

  <script>
    const money = (n) => "₹" + Number(n || 0).toLocaleString("en-IN", { maximumFractionDigits: 2 });
    const monthPicker = document.getElementById("monthPicker");
    const now = new Date();
    const pad = (v) => String(v).padStart(2, "0");
    monthPicker.value = `${now.getFullYear()}-${pad(now.getMonth() + 1)}`;
    document.getElementById("txDate").value = `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;

    document.querySelectorAll(".tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        ["addTab", "csvTab", "budgetTab"].forEach((id) => {
          document.getElementById(id).classList.toggle("hide", id !== btn.dataset.tab);
        });
      });
    });

    async function callApi(url, opts = {}) {
      const res = await fetch(url, {
        headers: { "Content-Type": "application/json" },
        ...opts,
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "Something went wrong");
      return data;
    }

    function esc(s) {
      return String(s).replace(/[&<>"']/g, (c) => ({
        "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
      }[c]));
    }

    function drawDailyChart(series) {
      const box = document.getElementById("dailyChart");
      const top = Math.max(...series.map((d) => d.amount), 1);
      const w = 740, h = 145, bottom = 22, padTop = 10;
      const bw = Math.floor((w - 20) / series.length) - 4;
      const bars = series.map((d, i) => {
        const bh = Math.round((d.amount / top) * (h - bottom - padTop));
        const x = 10 + i * (bw + 4);
        const y = h - bottom - bh;
        const color = d.amount > 0 ? "#0f766e" : "#e2e8f0";
        const lbl = (d.day === 1 || d.day % 5 === 0 || d.day === series.length)
          ? `<text x="${x + bw / 2}" y="${h - 5}" text-anchor="middle" font-size="10" fill="#64748b">${d.day}</text>`
          : "";
        return `<g>
          <rect x="${x}" y="${Math.max(y, padTop)}" width="${bw}" height="${Math.max(bh, 3)}" rx="3" fill="${color}">
            <title>Day ${d.day}: ${money(d.amount)}</title>
          </rect>${lbl}
        </g>`;
      }).join("");
      box.innerHTML = `<svg viewBox="0 0 ${w} ${h}" width="100%" height="145">${bars}</svg>`;
    }

    async function refresh() {
      const month = monthPicker.value;
      const s = await callApi(`/api/summary?month=${encodeURIComponent(month)}`);

      document.getElementById("kpiIncome").textContent = money(s.total_income);
      document.getElementById("kpiExpense").textContent = money(s.total_expense);
      document.getElementById("kpiSavings").textContent = money(s.net_savings);
      document.getElementById("kpiRate").textContent = `${s.savings_rate}%`;
      document.getElementById("kpiCount").textContent = `${s.transaction_count} entries`;
      document.getElementById("kpiMonth").textContent = s.month;

      const insBox = document.getElementById("insightsBox");
      insBox.innerHTML = s.insights.length
        ? s.insights.map((it) => `
            <div class="insight ${esc(it.level)}">
              <strong>${esc(it.title)}</strong>
              <span>${esc(it.detail)}</span>
            </div>`).join("")
        : `<div class="empty">Add a few entries or click "Load Sample Data" to see insights.</div>`;

      const catBox = document.getElementById("catBox");
      catBox.innerHTML = s.category_breakdown.length
        ? s.category_breakdown.map((c) => {
            const pct = c.budget ? Math.min(c.budget_pct, 100) : c.share_pct;
            const cls = c.budget && c.budget_pct > 100 ? "over" : (c.budget && c.budget_pct >= 80 ? "warn" : "");
            const txt = c.budget
              ? `${money(c.spent)} / ${money(c.budget)} (${c.budget_pct}%)`
              : `${money(c.spent)} (${c.share_pct}%)`;
            return `<div class="cat-item">
              <div class="cat-top"><strong>${esc(c.category)}</strong><span>${txt}</span></div>
              <div class="track"><div class="fill ${cls}" style="width:${pct}%"></div></div>
            </div>`;
          }).join("")
        : `<div class="empty">No expenses for ${esc(month)} yet.</div>`;

      drawDailyChart(s.daily_series);
      await loadRows();
    }

    async function loadRows() {
      const params = new URLSearchParams({
        month: monthPicker.value,
        category: document.getElementById("catFilter").value,
        q: document.getElementById("searchBox").value,
      });
      const data = await callApi(`/api/transactions?${params.toString()}`);
      const tbody = document.getElementById("txBody");
      if (!data.transactions.length) {
        tbody.innerHTML = `<tr><td colspan="6" class="empty">No matching transactions.</td></tr>`;
        return;
      }
      tbody.innerHTML = data.transactions.map((t) => {
        const sign = t.tx_type === "income" ? "+" : "-";
        const cls = t.tx_type === "income" ? "inc" : "exp";
        return `<tr>
          <td>${esc(t.tx_date)}</td>
          <td>${esc(t.description)}</td>
          <td><span class="tag">${esc(t.category)}</span></td>
          <td>${esc(t.payment_mode)}</td>
          <td class="num ${cls}"><strong>${sign}${money(t.amount)}</strong></td>
          <td class="num"><button class="btn-del" onclick="removeTx(${t.id})">Delete</button></td>
        </tr>`;
      }).join("");
    }

    window.removeTx = async (id) => {
      await callApi(`/api/transactions/${id}`, { method: "DELETE" });
      await refresh();
    };

    document.getElementById("txForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const msg = document.getElementById("txMsg");
      try {
        const res = await callApi("/api/transactions", {
          method: "POST",
          body: JSON.stringify({
            tx_date: document.getElementById("txDate").value,
            description: document.getElementById("txDesc").value,
            amount: document.getElementById("txAmount").value,
            tx_type: document.getElementById("txType").value,
            category: document.getElementById("txCategory").value,
            payment_mode: document.getElementById("txMode").value,
          }),
        });
        msg.textContent = `Saved under ${res.transaction.category}.`;
        document.getElementById("txDesc").value = "";
        document.getElementById("txAmount").value = "";
        monthPicker.value = res.transaction.tx_date.slice(0, 7);
        await refresh();
      } catch (err) {
        msg.textContent = err.message;
      }
    });

    document.getElementById("csvFile").addEventListener("change", async (e) => {
      const f = e.target.files[0];
      if (f) document.getElementById("csvText").value = await f.text();
    });

    document.getElementById("sampleCsvBtn").addEventListener("click", () => {
      const m = monthPicker.value;
      document.getElementById("csvText").value = [
        "date,description,amount,type",
        `${m}-05,Zomato Lunch Bowl,320,expense`,
        `${m}-06,Blinkit Milk & Fruits,480,expense`,
        `${m}-07,Uber Ride to Station,210,expense`,
        `${m}-08,Freelance Logo Bonus,4000,income`,
      ].join("\\n");
    });

    document.getElementById("importBtn").addEventListener("click", async () => {
      const msg = document.getElementById("csvMsg");
      try {
        const res = await callApi("/api/import-csv", {
          method: "POST",
          body: JSON.stringify({ csv_text: document.getElementById("csvText").value }),
        });
        msg.textContent = `Imported ${res.imported}, skipped ${res.skipped} duplicate(s).` +
          (res.errors.length ? ` Errors: ${res.errors.join("; ")}` : "");
        await refresh();
      } catch (err) {
        msg.textContent = err.message;
      }
    });

    document.getElementById("budgetForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const msg = document.getElementById("budgetMsg");
      try {
        const res = await callApi("/api/budgets", {
          method: "POST",
          body: JSON.stringify({
            category: document.getElementById("budgetCat").value,
            monthly_limit: document.getElementById("budgetLimit").value,
          }),
        });
        msg.textContent = `Saved: ${res.budget.category} limit set to ${money(res.budget.monthly_limit)}.`;
        document.getElementById("budgetLimit").value = "";
        await refresh();
      } catch (err) {
        msg.textContent = err.message;
      }
    });

    document.getElementById("seedBtn").addEventListener("click", async () => {
      await callApi("/api/seed-demo", {
        method: "POST",
        body: JSON.stringify({ month: monthPicker.value }),
      });
      await refresh();
    });

    document.getElementById("exportBtn").addEventListener("click", () => {
      window.location.href = `/api/export-csv?month=${encodeURIComponent(monthPicker.value)}`;
    });

    monthPicker.addEventListener("change", refresh);
    document.getElementById("catFilter").addEventListener("change", loadRows);
    document.getElementById("searchBox").addEventListener("input", loadRows);

    refresh();
  </script>
</body>
</html>
"""


def build_handler(db):
    class TrackOHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, status, ctype, data, headers=None):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            if headers:
                for k, v in headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _json(self, status, obj):
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send(status, "application/json; charset=utf-8", raw)

        def _body(self):
            size = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(min(size, 2_000_000))
            return json.loads(raw.decode("utf-8")) if raw else {}

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/":
                self._send(HTTPStatus.OK, "text/html; charset=utf-8", HTML_PAGE.encode("utf-8"))
                return
            if path == "/api/summary":
                month = qs.get("month", [this_month()])[0]
                self._json(HTTPStatus.OK, db.get_summary(month))
                return
            if path == "/api/transactions":
                month = qs.get("month", [""])[0] or None
                cat = qs.get("category", ["All"])[0]
                q = qs.get("q", [""])[0]
                self._json(HTTPStatus.OK, {"transactions": db.list_tx(month=month, category=cat, query=q)})
                return
            if path == "/api/budgets":
                self._json(HTTPStatus.OK, {"budgets": db.get_budgets()})
                return
            if path == "/api/export-csv":
                month = qs.get("month", [""])[0] or None
                out = db.export_csv(month=month)
                fname = f"tracko_{month or 'all'}.csv"
                self._send(
                    HTTPStatus.OK,
                    "text/csv; charset=utf-8",
                    out.encode("utf-8"),
                    {"Content-Disposition": f'attachment; filename="{fname}"'},
                )
                return

            self._json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def do_POST(self):
            path = urllib.parse.urlparse(self.path).path.rstrip("/")
            try:
                body = self._body()
                if path == "/api/transactions":
                    tx = db.add_tx(
                        body.get("tx_date", ""),
                        body.get("description", ""),
                        body.get("amount", ""),
                        body.get("tx_type", "expense"),
                        body.get("category", "Auto"),
                        body.get("payment_mode", "UPI"),
                    )
                    self._json(HTTPStatus.CREATED, {"transaction": tx})
                    return
                if path == "/api/import-csv":
                    self._json(HTTPStatus.OK, db.import_csv(body.get("csv_text", "")))
                    return
                if path == "/api/budgets":
                    b = db.set_budget(body.get("category", ""), body.get("monthly_limit", ""))
                    self._json(HTTPStatus.OK, {"budget": b})
                    return
                if path == "/api/seed-demo":
                    self._json(HTTPStatus.OK, db.load_sample_data(month=body.get("month")))
                    return
                self._json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            except (ValueError, json.JSONDecodeError) as err:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(err)})

        def do_DELETE(self):
            path = urllib.parse.urlparse(self.path).path.rstrip("/")
            m = re.match(r"^/api/transactions/(\d+)$", path)
            if not m:
                self._json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                return
            if not db.delete_tx(int(m.group(1))):
                self._json(HTTPStatus.NOT_FOUND, {"error": "Transaction not found"})
                return
            self._json(HTTPStatus.OK, {"deleted": True})

    return TrackOHandler


class TrackOTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = TrackODB(os.path.join(self.tmp.name, "test.db"))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), build_handler(self.db))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.db.close()
        self.tmp.cleanup()

    def _req(self, method, path, payload=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_categories_and_dates(self):
        self.assertEqual(guess_category("Swiggy Dinner"), "Food & Dining")
        self.assertEqual(guess_category("Blinkit Milk"), "Groceries")
        self.assertEqual(guess_category("Uber Auto"), "Transport")
        self.assertEqual(guess_category("Salary", "income"), "Income")
        self.assertEqual(parse_date("18/12/2026"), "2026-12-18")

    def test_csv_import_and_insights(self):
        sample = (
            "date,description,amount,type\n"
            "2026-12-01,Monthly Salary,50000,income\n"
            "2026-12-03,Swiggy Dinner,800,expense\n"
            "2026-12-05,Swiggy Dinner,900,expense\n"
        )
        code, r1 = self._req("POST", "/api/import-csv", {"csv_text": sample})
        self.assertEqual(code, 200)
        self.assertEqual(r1["imported"], 3)

        _, r2 = self._req("POST", "/api/import-csv", {"csv_text": sample})
        self.assertEqual(r2["imported"], 0)
        self.assertEqual(r2["skipped"], 3)

        self._req("POST", "/api/budgets", {"category": "Food & Dining", "monthly_limit": 1000})
        _, summary = self._req("GET", "/api/summary?month=2026-12")
        self.assertEqual(summary["total_expense"], 1700.0)
        titles = " ".join(i["title"] for i in summary["insights"])
        self.assertIn("Over budget in Food & Dining", titles)
        self.assertIn("Frequent spend: Swiggy Dinner", titles)

    def test_crud(self):
        code, created = self._req("POST", "/api/transactions", {
            "tx_date": "2026-12-10",
            "description": "Amazon Keyboard",
            "amount": 1500,
            "tx_type": "expense",
            "category": "Auto",
            "payment_mode": "Card",
        })
        self.assertEqual(code, 201)
        tx = created["transaction"]
        self.assertEqual(tx["category"], "Shopping")

        _, listed = self._req("GET", "/api/transactions?month=2026-12&category=Shopping")
        self.assertEqual(len(listed["transactions"]), 1)

        del_code, del_res = self._req("DELETE", f"/api/transactions/{tx['id']}")
        self.assertEqual(del_code, 200)
        self.assertTrue(del_res["deleted"])


def main():
    parser = argparse.ArgumentParser(description="TrackO expense tracker")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--db", default="tracko.db")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()

    if args.self_test:
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(TrackOTests)
        res = unittest.TextTestRunner(verbosity=2).run(suite)
        raise SystemExit(0 if res.wasSuccessful() else 1)

    db = TrackODB(args.db)
    server = ThreadingHTTPServer((args.host, args.port), build_handler(db))
    print(f"TrackO running on http://{args.host}:{args.port} (db: {args.db})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped TrackO.")
    finally:
        server.server_close()
        db.close()


if __name__ == "__main__":
    main()