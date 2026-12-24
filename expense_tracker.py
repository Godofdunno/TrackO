import argparse
import calendar
import csv
import hashlib
import io
import math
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
        "airtel", "jio", "jiofiber", "vi ", "vodafone", "recharge", "mobile bill", "dth",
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
            if re.search(r"(?<!\w)" + re.escape(w.strip()) + r"(?!\w)", text):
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
    if not math.isfinite(val) or round(val, 2) <= 0:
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
    text = csv_text.lstrip("\ufeff").strip()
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
                amount = parse_amount(abs(signed))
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

    def _fields(self, tx_date, description, amount, tx_type, category, payment_mode):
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

        return clean_date, desc[:140], amt, ttype, cat, mode

    def add_tx(self, tx_date, description, amount, tx_type="expense", category="", payment_mode="UPI", dedupe=False):
        fields = self._fields(tx_date, description, amount, tx_type, category, payment_mode)
        fp = row_hash(*fields[:4]) if dedupe else None
        created = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.lock, self.conn:
            cur = self.conn.execute(
                """INSERT INTO transactions
                   (tx_date, description, amount, tx_type, category, payment_mode, fingerprint, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(fingerprint) DO NOTHING""",
                (*fields, fp, created),
            )
            if not cur.rowcount:
                return None
            return dict(self.conn.execute("SELECT * FROM transactions WHERE id=?", (cur.lastrowid,)).fetchone())

    def edit_tx(self, tx_id, tx_date, description, amount, tx_type, category, payment_mode):
        fields = self._fields(tx_date, description, amount, tx_type, category, payment_mode)
        # Keep the original import fingerprint so re-importing the source file
        # cannot undo a manual correction by inserting the original row again.
        with self.lock, self.conn:
            cur = self.conn.execute(
                """UPDATE transactions SET tx_date=?, description=?, amount=?,
                   tx_type=?, category=?, payment_mode=? WHERE id=?""",
                (*fields, tx_id),
            )
            if not cur.rowcount:
                return None
            return dict(self.conn.execute("SELECT * FROM transactions WHERE id=?", (tx_id,)).fetchone())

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

    def list_tx(self, month=None, category=None, query=None, limit=-1):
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
        if not MONTH_RE.fullmatch(month) or not 1 <= int(month[-2:]) <= 12:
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
            elapsed = today.day if month == this_month() else total_days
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
        rows = self.list_tx(month=month, limit=-1)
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
            if cat not in self.get_budgets():
                self.set_budget(cat, cap)

        return {"added": added, "month": target}


HTML_PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>TrackO · Monthly overview</title>
<style>
*{box-sizing:border-box}
:root{color-scheme:light;--bg:#f4f6f9;--card:#fff;--ink:#162841;--muted:#5d6e82;--line:#e0e7ee;--green:#007660;--soft:#e1f7ef;--red:#ba4337;--chart:#00a384;--shade:#edf2f6;--nav:#102e36}
:root.dark{color-scheme:dark;--bg:#0d1722;--card:#162432;--ink:#edf5fe;--muted:#a7bacb;--line:#2c4051;--green:#5bdfba;--soft:#193f39;--red:#ff9385;--chart:#47d5ad;--shade:#213242;--nav:#10393d}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.5 "Segoe UI",system-ui,sans-serif;font-variant-numeric:tabular-nums}
header{background:var(--card);border-bottom:1px solid var(--line)}
main,nav{max-width:1216px;margin:auto;padding:0 28px}
main{padding-bottom:55px}
nav,.row,.group,.brand,button,.legend>div,.barline,summary,.keys{display:flex;align-items:center;gap:10px}
nav,.row,.barline,summary{justify-content:space-between}
nav{min-height:70px;flex-wrap:wrap;padding-block:11px}
.brand{font-weight:800;font-size:23px;letter-spacing:-1px}
.brand svg{width:34px;height:34px}
.badge{color:var(--green);background:var(--soft);padding:4px 10px;border-radius:20px;font-size:12px;font-weight:600;letter-spacing:0}
h1,h2,p{margin:0}h1{font-size:clamp(24px,3vw,31px);letter-spacing:-1.1px;line-height:1.25}h2,summary{font-size:17px;letter-spacing:-.35px;font-weight:650}
p,small,.muted,th{color:var(--muted)}small{font-size:12px}
button,input,select,textarea{min-width:0;max-width:100%;font:inherit;color:inherit;border:1px solid var(--line);background:var(--card);padding:9px 12px;border-radius:9px}
button,summary,select{cursor:pointer}button{justify-content:center;font-size:13px;font-weight:600;white-space:nowrap;gap:7px}
button:hover{background:var(--shade)}button:disabled{opacity:.45;cursor:default}button.primary{background:#00785f;color:white;border-color:transparent}button.primary:hover{background:#00624f}
.icon{width:18px;height:18px;vertical-align:middle;flex-shrink:0}
.plain{background:transparent;border:0;padding:7px;color:var(--muted)}.link{color:var(--green);background:none;border:0;padding:5px}
:focus-visible{outline:3px solid #4d9ffc;outline-offset:2px}
.heading{margin:26px 0 20px}.heading p{margin-top:4px}
.month{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:3px;gap:0}
.month input{font-weight:600;padding:4px;border:0;max-width:172px}
.cards,.charts{display:grid;gap:18px;margin-bottom:18px}
.cards{grid-template-columns:1.16fr 1fr 1fr}.charts{grid-template-columns:1.45fr 1fr}
article,details{min-width:0;background:var(--card);border:1px solid var(--line);box-shadow:0 2px 4px #12283503;border-radius:17px;padding:20px 23px}
.cards article{position:relative;overflow:hidden}
.label{display:flex;align-items:center;gap:9px;font-weight:600;color:var(--muted)}
.symbol{display:grid;place-items:center;border-radius:10px;width:32px;height:32px;color:var(--green);background:var(--soft)}
.out{color:#bc5828;background:#fff0e7}
.hero{background:var(--nav);color:white;border-color:transparent;isolation:isolate}
.hero .label,.hero small{color:#cae5e2}.hero .symbol{color:#79f6d5;background:#ffffff17}
.hero>svg{position:absolute;width:74%;height:102%;right:0;bottom:0;z-index:-1}
.number{font-size:clamp(24px,2.7vw,34px);line-height:1.25;font-weight:650;letter-spacing:-1px;margin:9px 0 4px;overflow-wrap:anywhere}
#rate{color:#82f4cd;font-weight:600}
.segment{display:flex;padding:3px;background:var(--bg);border-radius:9px}
.segment button{border:none;background:none;color:var(--muted);padding:5px 10px;font-size:12px}
.segment [aria-pressed=true]{background:var(--card);color:var(--green);box-shadow:0 1px 4px #13254219}
#trend{height:206px;position:relative;margin-top:10px}
#trend svg{width:100%;height:100%;overflow:visible}
#trend text{font:11px "Segoe UI",sans-serif;fill:var(--muted)}
#cursor{font-size:12px;color:var(--muted);min-height:19px;margin-top:4px}
.split{display:grid;grid-template-columns:42% 1fr;align-items:center;gap:17px;min-height:225px;margin-top:8px}
.donut{width:100%;max-width:172px;aspect-ratio:1;border-radius:50%;display:grid;place-items:center;margin:auto}
.core{width:76%;aspect-ratio:1;border-radius:50%;background:var(--card);display:flex;flex-direction:column;align-items:center;justify-content:center}
.core b{font-size:25px;letter-spacing:-1px}
.legend>div{font-size:13px;gap:7px;padding:5px 0}.dot{display:inline-block;width:9px;height:9px;flex:none;border-radius:50%}.legend b{margin-left:auto;font-weight:600}
details{padding:0;margin-bottom:18px}summary{padding:14px 22px;list-style:none}summary::-webkit-details-marker{display:none}
summary:after{content:'+';font-size:20px;color:var(--muted)}details[open] summary:after{content:'−'}
.keys{flex-wrap:wrap;gap:6px 16px}.keys small{font-weight:400;letter-spacing:0}
#budgets,#insights{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(280px,100%),1fr));padding:0 22px 18px;gap:18px}
#insights:empty{display:none}
.barline{font-size:13px}.track{height:6px;background:var(--shade);border-radius:6px;overflow:hidden;margin-top:7px}.track i{display:block;height:100%;border-radius:6px}
#insights div{background:var(--bg);padding:12px;border-radius:10px;font-size:13px}
.controls{display:flex;flex-wrap:wrap;gap:7px}.controls>*{font-size:13px;padding:7px 9px}
.controls input{width:186px}.ledger>.row{flex-wrap:wrap}.scroll{overflow:auto;margin:16px -23px 8px}
table{border-collapse:collapse;width:100%;text-align:left;white-space:nowrap}
th{background:var(--bg);font-size:12px;font-weight:600}
th,td{padding:11px 13px;border-block:1px solid var(--line)}td:first-child,th:first-child{padding-left:23px}
td:first-child{max-width:250px;text-overflow:ellipsis;overflow:hidden;font-weight:600}td:nth-child(5),th:nth-child(5){text-align:right}
td:last-child{width:100px;text-align:center}td .plain{display:inline-flex}td .dot{margin-right:8px}
tr:hover td{background:var(--bg)}.inc{color:var(--green)}.del{color:var(--red)}
.empty{text-align:center;padding:30px;color:var(--muted)}
dialog{width:min(500px,94%);border-radius:18px;background:var(--card);color:inherit;border:1px solid var(--line);padding:22px;box-shadow:0 16px 80px #001d3240}
dialog::backdrop{background:#071c3077;backdrop-filter:blur(3px)}
dialog h2{font-size:21px}dialog .row{margin-bottom:16px}
form{display:grid;gap:15px;grid-template-columns:repeat(2,minmax(0,1fr))}
label{display:grid;gap:5px;font-size:13px;font-weight:600}label>*{width:100%;font-weight:400}
.wide{grid-column:1/-1}.msg{color:var(--red);margin-top:10px}
#notice{position:fixed;bottom:24px;left:50%;transform:translateX(-50%);padding:13px 20px;color:white;border-radius:10px;background:#143e3e;box-shadow:0 5px 22px #10182033;z-index:4}
#notice:empty,.msg:empty,[hidden]{display:none!important}.demo .local{display:none}
@media(max-width:970px){.charts{grid-template-columns:1fr 1fr}.split{display:flex;flex-direction:column;gap:6px}.donut{max-width:115px}.legend{width:100%}.legend>div{padding:2px 0}.charts article{padding:16px}.cards article{padding:15px}.cards,.charts{gap:10px}}
@media(max-width:760px){nav,main{padding-inline:14px}.heading{align-items:flex-start;flex-wrap:wrap;margin:18px 0}.cards{grid-template-columns:1fr 1fr}.hero{grid-column:1/-1}.hero>svg{width:55%}.charts{grid-template-columns:1fr}.split{display:grid;min-height:140px;gap:12px}.donut{max-width:146px}
nav .group{gap:5px;flex-wrap:wrap}nav button{padding:8px}.heading p{font-size:12px}.brand{font-size:20px}.label{font-size:13px}
.controls>*{flex:1 1 42%;width:100%}.controls{width:100%}.ledger{padding:15px}.scroll{margin-inline:-15px}.cards article{padding:13px}.number{font-size:23px}.hero .number{font-size:30px}
td:nth-child(3),th:nth-child(3),td:nth-child(4),th:nth-child(4){display:none}td:first-child,th:first-child{padding-left:12px;max-width:36vw}td,th{padding:8px 4px;font-size:13px}td:last-child{width:76px}.compact{display:block!important;font-weight:400}.legend>div{font-size:12px}
}
@media(max-width:460px){.brand .badge{display:none}.local.actions{width:100%}.group button{font-size:12px}.symbol{width:25px;height:25px}.charts h2{font-size:15px}.cards small{font-size:11px}.split{grid-template-columns:36% 1fr}nav .group{margin-left:auto}.charts article{padding:13px}.legend>div{gap:5px}.group{gap:5px}.segment button{padding:5px 6px}}
.compact{display:none}@media(max-width:380px){.charts .row{flex-wrap:wrap}.cards small{font-size:10px}.legend>div{font-size:11px}.ledger td .plain{padding:5px}.number{font-size:20px}.hero .number{font-size:28px}}
</style>
</head>
<body>
<header><nav>
<div class="brand"><svg viewBox="0 0 36 36" aria-hidden="true"><rect width="36" height="36" rx="11" fill="#00785f"/><path d="M9 24v-6m9 6V9m9 15V14" stroke="#b4ffdf" stroke-width="4" stroke-linecap="round"/></svg>TrackO <span class="badge" id="mode"></span></div>
<div class="group">
<button class="plain" id="theme" title="Change theme" aria-label="Toggle dark mode"></button>
<button class="local" id="dataBtn">CSV &amp; data</button>
<button class="primary" id="add"><span aria-hidden="true">＋</span> Add entry</button>
</div></nav></header>
<main>
<div class="row heading"><div><h1>Monthly overview</h1><p id="subtitle"></p></div>
<div class="group month"><button class="plain" id="back" aria-label="Previous month">‹</button><input type="month" id="month" aria-label="Month" min="0002-01" max="9999-12" required><button class="plain" id="next" aria-label="Next month">›</button></div></div>
<div class="cards">
<article class="hero">
<svg viewBox="0 0 280 160" preserveAspectRatio="none" aria-hidden="true"><defs><linearGradient id="fade"><stop stop-color="#29d7aa" stop-opacity="0"/><stop offset="1" stop-color="#29d7aa" stop-opacity=".2"/></linearGradient></defs>
<path id="wave" d="M0 165Q110 142 157 65T305 66L305 180H0" fill="url(#fade)"/><use href="#wave" y="20"/><use href="#wave" y="40"/><use href="#wave" y="60"/></svg>
<div class="label"><span class="symbol" data-icon="wallet"></span>Net savings</div>
<div class="number" id="net">—</div><small id="rate"></small>
</article>
<article><div class="label"><span class="symbol" data-icon="in"></span>Income</div><div class="number" id="income">—</div><small id="ins"></small></article>
<article><div class="label"><span class="symbol out" data-icon="out"></span>Expenses</div><div class="number" id="expense">—</div><small id="outs"></small></article>
</div>
<div class="charts">
<article><div class="row"><h2>Spending trend</h2><div class="segment"><button id="total" aria-pressed="true">Running total</button><button id="daily" aria-pressed="false">Daily</button></div></div>
<div id="trend" role="img" aria-label="Spending by day"></div><div id="cursor"></div></article>
<article><div class="row"><h2>Spending by category</h2><button class="link" id="setBudget">Set budget</button></div>
<div class="split"><div class="donut" id="ring"><div class="core"><b id="categories">0</b><small>Categories</small></div></div><div class="legend" id="legend"></div></div></article>
</div>
<details id="details"><summary><span class="keys">Budgets &amp; insights <small id="budgetCount"></small></span></summary><div id="budgets"></div><div id="insights"></div></details>
<article class="ledger">
<div class="row"><h2>Transactions</h2><div class="controls">
<input type="search" id="query" placeholder="Search transactions" aria-label="Search transactions">
<select id="filter" aria-label="Category"><option value="">All categories</option></select>
<select id="kind" aria-label="Transaction type"><option value="">All types</option><option value="expense">Expenses</option><option value="income">Income</option></select>
<select id="sort" aria-label="Sort transactions"><option value="new">Newest first</option><option value="old">Oldest first</option><option value="high">Highest amount</option><option value="low">Lowest amount</option></select>
</div></div>
<div class="scroll"><table><thead><tr><th>Description</th><th>Date</th><th>Category</th><th>Payment</th><th>Amount</th><th>Actions</th></tr></thead><tbody id="rows"></tbody></table></div>
<div class="row"><small id="count"></small><div class="group"><button id="prevPage">Previous</button><button id="nextPage">Next</button></div></div>
</article>
</main>
<dialog id="entry"><div class="row"><h2 id="entryTitle">Add entry</h2><button class="plain close" aria-label="Close">✕</button></div>
<form id="editor">
<label class="wide">Description<input id="desc" required maxlength="140" placeholder="e.g. Groceries" autofocus></label>
<label>Amount (₹)<input id="amount" type="number" min=".01" step=".01" required placeholder="0.00"></label>
<label>Date<input type="date" min="0002-01-01" max="9999-12-31" id="date" required></label>
<label>Type<select id="type"><option value="expense">Expense</option><option value="income">Income</option></select></label>
<label>Payment<select id="payment"><option>UPI</option><option>Card</option><option>Bank</option><option>Cash</option></select></label>
<label class="wide">Category<select id="category"><option value="Auto">Auto-categorize</option></select></label>
<button class="primary wide" id="save">Save entry</button></form><p class="msg" role="alert"></p></dialog>
<dialog id="budget"><div class="row"><h2>Monthly budget</h2><button class="plain close" aria-label="Close">✕</button></div>
<form id="budgetForm"><label class="wide">Category<select id="budgetCat"></select></label><label class="wide">Monthly limit (₹)<input type="number" min=".01" step=".01" id="limit" required></label>
<p class="wide">The same limit applies to this category every month.</p><button class="primary wide">Save budget</button></form><p class="msg" role="alert"></p></dialog>
<dialog id="data"><div class="row"><h2>CSV &amp; data</h2><button class="plain close" aria-label="Close">✕</button></div>
<form id="csvForm"><button type="button" id="export" class="wide">Export CSV for selected month</button>
<label class="wide">Import transactions<input id="file" type="file" accept=".csv,text/csv"></label>
<label class="wide">Or paste CSV rows<textarea rows="5" required id="csv" placeholder="date,description,amount,type"></textarea></label>
<button type="button" id="fill">Fill example</button><button class="primary">Import CSV</button>
<button class="wide" id="seed" type="button">Load sample data</button></form>
<p class="msg" role="alert"></p></dialog>
<div id="notice" role="status"></div>
<script>

const $ = id => document.getElementById(id);
const today = new Date();
const pad = n => String(n).padStart(2,'0');
const current = today.getFullYear()+'-'+pad(today.getMonth()+1);
const money = n => (Math.round(n*100)<0?'−':'')+'₹'+Math.abs(n).toLocaleString('en-IN',{minimumFractionDigits:Math.round(Math.abs(n)*100)%100?2:0,maximumFractionDigits:2});
const esc = s => String(s).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');
const cats = ['Food & Dining','Groceries','Transport','Bills & Rent','Shopping','Entertainment','Health','Education','Income','Other'];
const colors = ['#ff9062','#4a89df','#d4952d','#0baf91','#8a7aea','#da73a5','#45b6d6','#969ed4','#279261','#94a4b4'];
const color = c => colors[cats.indexOf(c)] || '#94a4b4';
const paths = {wallet:'M20 7H5a2 2 0 0 1 0-4h13v4M3 5v14a2 2 0 0 0 2 2h15V7M20 12h-6v4h6',in:'M18 6 6 18M6 7v11h11',out:'M6 18 18 6M7 6h11v11',moon:'M21 13A9 9 0 0 1 11 3a9 9 0 1 0 10 10',sun:'M17 12a5 5 0 1 1-10 0 5 5 0 1 1 10 0M12 1v2m0 18v2M1 12h2m18 0h2M4 4l2 2m12 12 2 2M4 20l2-2M18 6l2-2',edit:'M4 16 16 4l4 4L8 20H4zM13 7l4 4',delete:'M4 6h16M9 6V3h6v3M6 6l1 15h10l1-15M10 10v7m4-7v7'};
const icon = n => '<svg class="icon" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" stroke-width="1.8"><path d="'+paths[n]+'"/></svg>';
document.querySelectorAll('[data-icon]').forEach(el=>el.innerHTML=icon(el.dataset.icon));
$('month').value=current;
let items=[], summary, page=0, daily=false, editId=null, revision=0, timer;
const month=()=>$('month').value;
const demo = false;
async function api(path, method='GET', payload) {
  const res = await fetch('/api/' + path, {
    method, headers: {'Content-Type':'application/json'}, body: JSON.stringify(payload)
  });
  const result = await res.json();
  if (!res.ok) throw new Error(result.error || 'Request failed.');
  return result;
}
document.body.classList.toggle('demo',demo);
$('mode').textContent=demo?'Live demo':'Local';
$('subtitle').textContent=demo?'Sample data only. Reload to reset your changes.':'Your transactions are stored on this computer.';
if(demo)$('category').options[0].textContent='Default (Other or Income)';
for(const c of cats){
  for(const id of ['category','budgetCat','filter']){
    if(id!=='budgetCat'||c!=='Income')$(id).add(new Option(c,c));
  }
}
function theme(dark){
  document.documentElement.classList.toggle('dark',dark);
  $('theme').innerHTML=icon(dark?'sun':'moon');
  $('theme').setAttribute('aria-pressed',dark);
}
try{theme(localStorage.getItem('tracko-theme')==='dark')}catch{theme(false)}
$('theme').onclick=()=>{
  const dark=!document.documentElement.classList.contains('dark');
  theme(dark);
  try{localStorage.setItem('tracko-theme',dark?'dark':'light')}catch{}
};
function notice(s){
  clearTimeout(timer);$('notice').textContent=s;
  timer=setTimeout(()=>$('notice').textContent='',4000);
}
function chart(){
  if(!summary)return;
  $('daily').setAttribute('aria-pressed',daily);
  $('total').setAttribute('aria-pressed',!daily);
  let running=0;
  const values=summary.daily_series.map(d=>daily?d.amount:running+=d.amount);
  const w=Math.max(235,$('trend').clientWidth), left=54, width=w-left-10;
  const step=width/values.length, x=i=>left+(i+.5)*step;
  const peak=Math.max(1,...values), unit=10**Math.floor(Math.log10(peak));
  const max=Math.ceil(peak/unit*2)*unit/2, y=v=>178-156*v/max;
  const fmt=v=>v>=100000?'₹'+ +(v/100000).toFixed(1)+'L':v>=1000?'₹'+ +(v/1000).toFixed(1)+'k':money(v);
  let html='<svg viewBox="0 0 '+w+' 206" aria-hidden="true"><defs><linearGradient id="area" x1="0" y1="0" x2="0" y2="1"><stop stop-color="var(--chart)" stop-opacity=".28"/><stop offset="1" stop-color="var(--chart)" stop-opacity=".015"/></linearGradient></defs>';
  for(let i=0;i<5;i++){
    const v=max*i/4;
    html+='<path d="M'+left+' '+y(v)+'h'+width+'" stroke="var(--line)" stroke-dasharray="4 4"/><text x="0" y="'+(y(v)+4)+'">'+fmt(v)+'</text>';
  }
  if(!daily){
    const line='M'+left+' 178 '+values.map((v,i)=>'L'+x(i)+' '+y(v)).join(' ');
    html+='<path d="'+line+'V178Z" fill="url(#area)"/><path d="'+line+'" stroke="var(--chart)" stroke-width="3" stroke-linejoin="round" fill="none"/>';
  }
  values.forEach((v,i)=>{
    if(daily)html+='<rect x="'+(x(i)-step*.35)+'" y="'+y(v)+'" width="'+step*.7+'" height="'+(178-y(v))+'" rx="2" fill="var(--chart)"/>';
    if(i===0||i===values.length-1||((i+1)%(w<380?10:5)===0&&i<values.length-3))
      html+='<text text-anchor="middle" x="'+x(i)+'" y="199">'+(i+1)+'</text>';
  });
  const caption=summary.total_expense?'Peak spending day · '+(summary.daily_series.reduce((a,b)=>a.amount>b.amount?a:b)).day+' '+new Date(month()+'-01T12:00').toLocaleString('en',{month:'short'})+' · '+money(Math.max(...summary.daily_series.map(d=>d.amount))):'No spending recorded this month.';
  $('trend').innerHTML=html+'<circle id="point" r="4" fill="var(--chart)" opacity="0"/></svg>';
  $('trend').setAttribute('aria-label',caption);
  $('cursor').textContent=caption;
  $('trend').onpointermove=e=>{
    const i=Math.min(values.length-1,Math.max(0,Math.floor((e.clientX-$('trend').getBoundingClientRect().left-left)/step)));
    $('point').setAttribute('cx',x(i));$('point').setAttribute('cy',y(values[i]));$('point').setAttribute('opacity',1);
    $('cursor').textContent='Day '+(i+1)+' · '+(daily?'Spent ':'Running total ')+money(values[i]);
  };
  $('trend').onpointerleave=()=>{$('cursor').textContent=caption;$('point').setAttribute('opacity',0)};
}
$('daily').onclick=()=>{daily=true;chart()};
$('total').onclick=()=>{daily=false;chart()};
window.addEventListener('resize',chart);
function breakdown(s){
  const active=s.category_breakdown.filter(c=>c.spent>0);
  let angle=0;
  const segments=active.map(c=>{
    const start=angle;angle+=360*c.spent/s.total_expense;
    return color(c.category)+' '+start+'deg '+angle+'deg';
  });
  $('ring').style.background=segments.length?'conic-gradient('+segments.join(',')+')':'var(--shade)';
  $('categories').textContent=active.length;
  $('legend').innerHTML=active.map(c=>'<div><i class="dot" style="background:'+color(c.category)+'"></i>'+esc(c.category)+'<b>'+money(c.spent)+'</b></div>').join('')||'<p>No expenses yet.</p>';
  const budgets=s.category_breakdown.filter(c=>c.budget);
  const over=budgets.filter(c=>c.spent>c.budget).length;
  $('budgetCount').textContent=budgets.length?budgets.length+' limits · '+over+' exceeded':'No limits set';
  $('budgets').innerHTML=budgets.map(c=>'<div><div class="barline"><b>'+esc(c.category)+'</b><span>'+money(c.spent)+' / '+money(c.budget)+'</span></div><div class="track"><i style="width:'+Math.min(c.budget_pct,100)+'%;background:'+(c.spent>c.budget?'var(--red)':'var(--chart)')+'"></i></div><small>'+money(Math.abs(c.spent-c.budget))+(c.spent>c.budget?' over':' left')+'</small></div>').join('')||'<p>Use Set budget to add a monthly category limit.</p>';
  $('insights').innerHTML=s.insights.map(it=>'<div><strong>'+esc(it.title)+'</strong><p>'+esc(it.detail)+'</p></div>').join('');
}
function table(){
  const text=$('query').value.trim().toLowerCase(), cat=$('filter').value, kind=$('kind').value;
  const matches=items.filter(t=>(!cat||cat===t.category)&&(!kind||kind===t.tx_type)&&[t.description,t.category,t.payment_mode,t.tx_date].some(v=>v.toLowerCase().includes(text)));
  const byDate=(a,b)=>b.tx_date.localeCompare(a.tx_date)||b.id-a.id;
  matches.sort({new:byDate,old:(a,b)=>byDate(b,a),high:(a,b)=>b.amount-a.amount,low:(a,b)=>a.amount-b.amount}[$('sort').value]);
  const size=10, n=matches.length;
  page=Math.max(0,Math.min(page,Math.ceil(n/size)-1));
  const start=page*size;
  $('rows').innerHTML=matches.slice(start,start+size).map(t=>{
    const inc=t.tx_type==='income';
    return '<tr><td title="'+esc(t.description)+'">'+esc(t.description)+'<small class="compact">'+esc(t.category)+' · '+esc(t.payment_mode)+'</small></td><td>'+t.tx_date.slice(-2)+' '+new Date(t.tx_date+'T12:00').toLocaleString('en',{month:'short'})+'</td><td><i class="dot" style="background:'+color(t.category)+'"></i>'+esc(t.category)+'</td><td>'+esc(t.payment_mode)+'</td><td><b class="'+(inc?'inc':'')+'">'+(inc?'+':'−')+money(t.amount)+'</b></td><td><button title="Edit" aria-label="Edit '+esc(t.description)+'" class="plain" data-edit="'+t.id+'">'+icon('edit')+'</button><button title="Delete" aria-label="Delete '+esc(t.description)+'" class="plain del" data-delete="'+t.id+'">'+icon('delete')+'</button></td></tr>';
  }).join('')||'<tr><td colspan="6" class="empty">'+(items.length?'No matches. Try another filter.':'No entries this month. Use Add entry to get started.')+'</td></tr>';
  $('count').textContent=n?(start+1)+'–'+Math.min(n,start+size)+' of '+n:'0 entries';
  $('prevPage').disabled=page===0;$('nextPage').disabled=start+size>=n;
}
async function refresh(){
  const id=++revision, m=month();
  const [s,data]=await Promise.all([api('summary?month='+m),api('transactions?month='+m)]);
  if(id!==revision)return;
  items=data.transactions;summary=s;
  $('net').textContent=money(s.net_savings);$('expense').textContent=money(s.total_expense);$('income').textContent=money(s.total_income);
  $('rate').textContent=s.total_income?s.savings_rate+'% of income saved':'No income recorded';
  const incomeCount=items.filter(t=>t.tx_type==='income').length;
  const count=n=>n+' transaction'+(n===1?'':'s');
  $('ins').textContent=count(incomeCount);$('outs').textContent=count(items.length-incomeCount);
  chart();breakdown(s);table();
}
function resetFilters(){
  ['query','filter','kind'].forEach(id=>$(id).value='');page=0;
}
function changeMonth(){
  if(!$('month').checkValidity())$('month').value=current;
  page=0;refresh().catch(e=>notice(e.message));
}
$('month').onchange=changeMonth;
$('back').onclick=()=>{$('month').stepDown();changeMonth()};
$('next').onclick=()=>{$('month').stepUp();changeMonth()};
for(const id of ['query','filter','kind','sort'])$(id).oninput=()=>{page=0;table()};
$('prevPage').onclick=()=>{page--;table()};$('nextPage').onclick=()=>{page++;table()};
function openPanel(id){
  const panel=$(id);panel.querySelector('.msg').textContent='';panel.showModal();
}
document.querySelectorAll('.close').forEach(b=>b.onclick=()=>b.closest('dialog').close());
function editor(t){
  editId=t?.id??null;
  $('editor').reset();
  $('entryTitle').textContent=t?'Edit transaction':'Add entry';
  $('save').textContent=t?'Save changes':'Save entry';
  $('date').value=t?.tx_date||month()+'-'+(current===month()?pad(today.getDate()):'01');
  if(t){
    $('desc').value=t.description;$('amount').value=t.amount;$('category').value=t.category;
    $('type').value=t.tx_type;$('payment').value=t.payment_mode;
  }
  openPanel('entry');
}
$('add').onclick=()=>editor();
$('type').onchange=()=>{$('category').value=$('type').value==='income'?'Income':'Auto'};
$('rows').onclick=async e=>{
  const b=e.target.closest('button');if(!b)return;
  const t=items.find(r=>r.id===Number(b.dataset.edit||b.dataset.delete));if(!t)return;
  if(b.dataset.edit)return editor(t);
  if(!confirm('Delete “'+t.description+'” ('+money(t.amount)+')?'))return;
  try{await api('transactions/'+t.id,'DELETE');await refresh();notice('Entry deleted.')}catch(err){notice(err.message)}
};
function submit(form,task){
  $(form).onsubmit=async e=>{
    e.preventDefault();
    const panel=$(form).closest('dialog'), button=e.submitter||$(form).querySelector('button.primary');
    if(button.disabled)return;button.disabled=true;
    try{
      const msg=await task();panel.close();notice(msg);
      await refresh().catch(()=>notice('Saved. Reload to refresh the dashboard.'));
    }catch(error){panel.querySelector('.msg').textContent=error.message}
    finally{button.disabled=false}
  };
}
submit('editor',async()=>{
  const payload={tx_date:$('date').value,description:$('desc').value.trim(),amount:$('amount').value,tx_type:$('type').value,category:$('category').value,payment_mode:$('payment').value};
  if(!payload.description)throw Error('Enter a description.');
  const result=await api('transactions'+(editId?'/'+editId:''),editId?'PUT':'POST',payload);
  $('month').value=payload.tx_date.slice(0,7);resetFilters();
  return 'Saved under '+result.transaction.category+'.';
});
function showLimit(){$('limit').value=summary?.category_breakdown.find(c=>c.category===$('budgetCat').value)?.budget||''}
$('setBudget').onclick=()=>{showLimit();openPanel('budget')};$('budgetCat').onchange=showLimit;
submit('budgetForm',async()=>{
  await api('budgets','POST',{category:$('budgetCat').value,monthly_limit:$('limit').value});
  $('details').open=true;return 'Budget saved.';
});
$('dataBtn').onclick=()=>openPanel('data');
$('file').onchange=async()=>{const f=$('file').files[0];if(f)$('csv').value=await f.text()};
$('fill').onclick=()=>{$('csv').value=['date,description,amount,type',month()+'-05,Lunch,320,expense',month()+'-08,Freelance,4000,income'].join('\n')};
$('export').onclick=()=>{location.href='/api/export-csv?month='+month()};
submit('csvForm',async()=>{
  const r=await api('import-csv','POST',{csv_text:$('csv').value});
  const msg=r.imported+' imported, '+r.skipped+' duplicates skipped.';
  if(r.errors.length){await refresh();throw Error(msg+' '+r.errors.join(' '))}
  $('csvForm').reset();return msg;
});
$('seed').onclick=async()=>{
  if(!confirm('Add fictional records for this month and the previous month to this database? Existing limits will be kept.'))return;
  try{const r=await api('seed-demo','POST',{month:month()});$('data').close();await refresh();notice(r.added+' sample entries added.')}catch(err){notice(err.message)}
};
refresh().catch(e=>notice(e.message));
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

        def do_PUT(self):
            match = re.fullmatch(r"/api/transactions/([0-9]+)", urllib.parse.urlparse(self.path).path)
            if not match:
                return self._json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            try:
                data = self._body()
                keys = ("tx_date", "description", "amount", "tx_type", "category", "payment_mode")
                if not isinstance(data, dict) or any(not isinstance(data.get(k), str) for k in keys if k != "amount"):
                    raise ValueError("Complete all transaction fields.")
                tx = db.edit_tx(int(match[1]), *(data.get(k, "") for k in keys))
            except (ValueError, TypeError, OverflowError) as exc:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            if tx is None:
                return self._json(HTTPStatus.NOT_FOUND, {"error": "Transaction not found"})
            self._json(HTTPStatus.OK, {"transaction": tx})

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

    def test_edit(self):
        data = dict(tx_date="2026-01-04", description="Steam", amount=299, tx_type="expense",
                    category="Auto", payment_mode="Card")
        _, saved = self._req("POST", "/api/transactions", data)
        tx = saved["transaction"]
        self.assertEqual(tx["category"], "Entertainment")
        data.update(amount="399.50", tx_date="2026-02-04", description="Metro")
        _, changed = self._req("PUT", f"/api/transactions/{tx['id']}", data)
        self.assertEqual(changed["transaction"]["category"], "Transport")
        self.assertEqual(self.db.get_summary("2026-01")["transaction_count"], 0)
        self.assertEqual(self.db.get_summary("2026-02")["total_expense"], 399.5)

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


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.db = TrackODB(":memory:")
        self.addCleanup(self.db.close)

    def test_reimport_after_edit(self):
        csv_data = "date,description,amount,type\n2026-03-01,Metro,80,expense"
        self.db.import_csv(csv_data)
        tx = self.db.list_tx()[0]
        edited = self.db.edit_tx(tx["id"], "2026-03-02", "Bus", 90, "expense", "Auto", "Cash")
        self.assertEqual(edited["created_at"], tx["created_at"])
        self.assertEqual(self.db.import_csv(csv_data)["skipped"], 1)
        self.assertEqual(self.db.get_summary("2026-03")["total_expense"], 90)
        with self.assertRaises(ValueError):
            self.db.edit_tx(tx["id"], "2026-03-02", "Bus", -1, "expense", "Auto", "Cash")
        self.assertEqual(self.db.list_tx()[0]["amount"], 90)

    def test_amounts_and_categories(self):
        for invalid in ["nan", "inf", 0, 0.001, -4]:
            with self.assertRaises(ValueError):
                parse_amount(invalid)
        self.assertEqual(guess_category("Steam"), "Entertainment")
        self.assertEqual(guess_category("Chai tea"), "Food & Dining")
        self.assertEqual(guess_category("Books"), "Education")

    def test_complete_export(self):
        for i in range(5002):
            self.db.add_tx("2026-01-02", f"Item {i}", 1)
        self.assertEqual(len(self.db.list_tx()), 5002)
        self.assertEqual(len(list(csv.reader(io.StringIO(self.db.export_csv())))), 5003)

    def test_seed_preserves_budget(self):
        self.db.set_budget("Transport", 725)
        self.db.load_sample_data("2026-03")
        self.assertEqual(self.db.get_budgets()["Transport"], 725)


def main():
    parser = argparse.ArgumentParser(description="TrackO expense tracker")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--db", default="tracko.db")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()

    if args.self_test:
        suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromTestCase(cls)
                                   for cls in (TrackOTests, LedgerTests))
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