from flask import Flask, render_template, request, redirect, session, url_for, jsonify
from werkzeug.security import generate_password_hash, check_password_hash
import psycopg2
import psycopg2.extras
from datetime import datetime
import requests
import os

app = Flask(__name__, template_folder='../templates')
app.secret_key = os.environ.get('SECRET_KEY', 'default-super-secret-key-change-me')

# Shared currency -> symbol map used across routes
CURRENCY_SYMBOLS = {
    'USD': '$', 'EUR': '€', 'GBP': '£', 'JPY': '¥', 'CNY': '¥',
    'INR': '₹', 'BDT': '৳', 'PKR': '₨', 'LKR': 'Rs', 'NPR': '₨',
    'AED': 'د.إ', 'SAR': '﷼', 'QAR': 'ر.ق', 'KWD': 'د.ك',
    'SGD': 'S$', 'MYR': 'RM', 'THB': '฿', 'IDR': 'Rp', 'PHP': '₱',
    'VND': '₫', 'KRW': '₩', 'HKD': 'HK$', 'TWD': 'NT$',
    'AUD': 'A$', 'NZD': 'NZ$', 'CAD': 'C$', 'CHF': 'CHF',
    'BRL': 'R$', 'MXN': 'Mex$', 'ARS': 'AR$', 'ZAR': 'R',
    'NGN': '₦', 'KES': 'KSh', 'EGP': 'E£', 'TRY': '₺', 'RUB': '₽',
}

def get_db_connection():
    db_url = os.environ.get('DATABASE_URL')
    if not db_url:
        raise Exception("DATABASE_URL environment variable is missing.")
    conn = psycopg2.connect(db_url, cursor_factory=psycopg2.extras.DictCursor, sslmode='require')
    return conn

# Ensure tables and new columns exist safely on Vercel boot
try:
    conn = get_db_connection()
    cur = conn.cursor()
    
    cur.execute('''
        CREATE TABLE IF NOT EXISTS users (
            id SERIAL PRIMARY KEY,
            username TEXT UNIQUE NOT NULL,
            password TEXT NOT NULL,
            currency TEXT DEFAULT 'USD'
        )
    ''')
    
    cur.execute('''
        CREATE TABLE IF NOT EXISTS transactions (
            id SERIAL PRIMARY KEY,
            user_id INTEGER,
            type TEXT,
            amount REAL,
            category TEXT,
            date TEXT
        )
    ''')
    
    # Safely add columns if they don't exist for older accounts
    cur.execute('ALTER TABLE transactions ADD COLUMN IF NOT EXISTS user_id INTEGER;')
    cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS currency TEXT DEFAULT 'USD';")
    
    conn.commit()
    cur.close()
    conn.close()
except Exception as e:
    print("Database init pending or failed:", e)


@app.route('/signup', methods=['GET', 'POST'])
def signup():
    if request.method == 'POST':
        username = request.form['username']
        password = request.form['password']
        currency = request.form.get('currency', 'USD')
        hashed_password = generate_password_hash(password)
        
        try:
            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute("INSERT INTO users (username, password, currency) VALUES (%s, %s, %s)", (username, hashed_password, currency))
            conn.commit()
            cur.close()
            conn.close()
            return redirect('/login')
        except Exception:
            return render_template('signup.html', error="Username already exists!")
            
    return render_template('signup.html')

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form['username']
        password = request.form['password']
        
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT * FROM users WHERE username = %s", (username,))
        user = cur.fetchone()
        cur.close()
        conn.close()
        
        if user and check_password_hash(user['password'], password):
            session['user_id'] = user['id']
            session['username'] = user['username']
            session['currency'] = user['currency'] if user['currency'] else 'USD'
            return redirect('/')
        else:
            return render_template('login.html', error="Invalid username or password.")
            
    return render_template('login.html')

@app.route('/logout')
def logout():
    session.clear()
    return redirect('/login')

# --- NEW: Route to change currency on the fly ---
@app.route('/settings', methods=['POST'])
def settings():
    if 'user_id' not in session:
        return redirect('/login')
        
    new_currency = request.form.get('currency', 'USD')
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("UPDATE users SET currency = %s WHERE id = %s", (new_currency, session['user_id']))
    conn.commit()
    cur.close()
    conn.close()
    
    session['currency'] = new_currency
    return redirect('/')

@app.route('/')
def index():
    if 'user_id' not in session:
        return redirect('/login')
        
    current_user_id = session['user_id']
    user_currency = session.get('currency', 'USD')
    
    # Map the currency code to its symbol
    currency_symbol = CURRENCY_SYMBOLS.get(user_currency, '$')
    
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        # Fetch oldest-first so we can build a correct running balance,
        # then re-order for display afterwards.
        cur.execute("SELECT * FROM transactions WHERE user_id = %s ORDER BY date ASC, id ASC", (current_user_id,))
        all_transactions = cur.fetchall()
        cur.close()
        conn.close()
    except Exception as e:
        all_transactions = []
        print(e)

    # Attach a true, all-time running balance to every transaction, in
    # chronological order, before any month filtering happens.
    running_balance = 0.0
    enriched = []
    available_months = []
    for t in all_transactions:
        row = dict(t)
        if row['type'] == 'Credit':
            running_balance += row['amount']
        elif row['type'] == 'Debit':
            running_balance -= row['amount']
        row['running_balance'] = round(running_balance, 2)
        enriched.append(row)
        month_key = (row['date'] or '')[:7]
        if month_key and month_key not in available_months:
            available_months.append(month_key)

    available_months.sort(reverse=True)

    def month_label(key):
        try:
            return datetime.strptime(key + '-01', '%Y-%m-%d').strftime('%B %Y')
        except Exception:
            return key

    month_counts = {}
    for row in enriched:
        mk = (row['date'] or '')[:7]
        if mk:
            month_counts[mk] = month_counts.get(mk, 0) + 1

    month_options = [
        {'value': m, 'label': month_label(m), 'count': month_counts.get(m, 0)}
        for m in available_months
    ]

    # Monthly income-vs-expense trend, across the FULL history regardless of
    # any month filter, so the trend chart always shows the complete picture.
    monthly_totals = {}
    for row in enriched:
        month_key = (row['date'] or '')[:7]
        if not month_key:
            continue
        if month_key not in monthly_totals:
            monthly_totals[month_key] = {'credit': 0.0, 'debit': 0.0}
        if row['type'] == 'Credit':
            monthly_totals[month_key]['credit'] += row['amount']
        elif row['type'] == 'Debit':
            monthly_totals[month_key]['debit'] += row['amount']

    trend_months_sorted = sorted(monthly_totals.keys())  # chronological, oldest first
    trend_labels = [month_label(m) for m in trend_months_sorted]
    trend_income = [round(monthly_totals[m]['credit'], 2) for m in trend_months_sorted]
    trend_expenses = [round(monthly_totals[m]['debit'], 2) for m in trend_months_sorted]

    # The true, all-time balance (unaffected by any month filter)
    total_balance = running_balance

    selected_month = request.args.get('month', 'all')
    if selected_month != 'all' and selected_month not in available_months:
        selected_month = 'all'

    selected_month_label = 'All Time' if selected_month == 'all' else month_label(selected_month)

    if selected_month == 'all':
        filtered = enriched
    else:
        filtered = [t for t in enriched if (t['date'] or '')[:7] == selected_month]

    # Display transactions newest-first
    transactions = list(reversed(filtered))

    period_credit = 0.0
    period_debit = 0.0
    expenses_by_category = {}

    for t in filtered:
        amount = t['amount']
        if t['type'] == 'Credit':
            period_credit += amount
        elif t['type'] == 'Debit':
            period_debit += amount
            category = t['category']
            if category not in expenses_by_category:
                expenses_by_category[category] = 0.0
            expenses_by_category[category] += amount

    # Sort categories by spend, keep the top 6, roll the rest into "Other"
    # so the legend stays readable on small screens
    sorted_categories = sorted(expenses_by_category.items(), key=lambda x: x[1], reverse=True)
    MAX_SLICES = 6
    labels = []
    sizes = []
    if len(sorted_categories) > MAX_SLICES:
        top = sorted_categories[:MAX_SLICES - 1]
        rest = sorted_categories[MAX_SLICES - 1:]
        for cat, amt in top:
            labels.append(cat)
            sizes.append(round(amt, 2))
        other_total = sum(amt for _, amt in rest)
        labels.append('Other')
        sizes.append(round(other_total, 2))
    else:
        for cat, amt in sorted_categories:
            labels.append(cat)
            sizes.append(round(amt, 2))

    # Balance-over-time chart uses the TRUE cumulative running balance,
    # just restricted to points that fall within the selected period, so
    # the trend line during that month is accurate rather than reset to 0.
    timeline_dates = [t['date'] for t in filtered]
    timeline_balances = [t['running_balance'] for t in filtered]

    return render_template(
        'index.html',
        transactions=transactions,
        balance=total_balance,
        total_credit=period_credit,
        total_debit=period_debit,
        pie_labels=labels,
        pie_sizes=sizes,
        timeline_dates=timeline_dates,
        timeline_balances=timeline_balances,
        username=session['username'],
        currency_symbol=currency_symbol,
        user_currency=user_currency,
        month_options=month_options,
        selected_month=selected_month,
        selected_month_label=selected_month_label,
        trend_labels=trend_labels,
        trend_income=trend_income,
        trend_expenses=trend_expenses,
        all_transactions_count=len(all_transactions)
    )

@app.route('/insights', methods=['POST'])
def insights():
    if 'user_id' not in session:
        return jsonify({'error': 'Not logged in'}), 401

    current_user_id = session['user_id']
    user_currency = session.get('currency', 'USD')
    currency_symbol = CURRENCY_SYMBOLS.get(user_currency, '$')
    selected_month = request.args.get('month', 'all')

    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT * FROM transactions WHERE user_id = %s ORDER BY date ASC, id ASC", (current_user_id,))
        all_transactions = cur.fetchall()
        cur.close()
        conn.close()
    except Exception as e:
        print(e)
        return jsonify({'reply': "Couldn't load your transactions right now. Please try again shortly."})

    if selected_month == 'all':
        scoped = all_transactions
    else:
        scoped = [t for t in all_transactions if (t['date'] or '')[:7] == selected_month]

    if len(scoped) == 0:
        return jsonify({'reply': "There's no transaction data for this period yet, so there's nothing to summarize. Add a few transactions and check back."})

    total_credit = sum(t['amount'] for t in scoped if t['type'] == 'Credit')
    total_debit = sum(t['amount'] for t in scoped if t['type'] == 'Debit')

    category_totals = {}
    for t in scoped:
        if t['type'] == 'Debit':
            category_totals[t['category']] = category_totals.get(t['category'], 0) + t['amount']
    top_categories = sorted(category_totals.items(), key=lambda x: x[1], reverse=True)[:6]

    period_label = selected_month if selected_month != 'all' else 'all-time'
    summary_lines = [
        f"Period: {period_label}",
        f"Total income: {currency_symbol}{total_credit:.2f}",
        f"Total expenses: {currency_symbol}{total_debit:.2f}",
        f"Net: {currency_symbol}{(total_credit - total_debit):.2f}",
        "Top spending categories:"
    ]
    for cat, amt in top_categories:
        summary_lines.append(f"  - {cat}: {currency_symbol}{amt:.2f}")
    summary_text = "\n".join(summary_lines)

    api_key = os.environ.get('GEMINI_API_KEY')
    if not api_key:
        return jsonify({'reply': "AI Insights isn't set up yet. Add a GEMINI_API_KEY environment variable in your Vercel project settings to enable this feature (free from ai.google.dev)."})

    prompt = (
        "You are a friendly, practical personal finance assistant inside a budgeting app called Balance Manager. "
        "Given the transaction summary below, respond with two short parts:\n"
        "1. A brief 2-3 sentence summary of the spending pattern.\n"
        "2. Three specific, actionable savings tips based on the actual top spending categories shown. "
        "Be concrete, not generic. Keep the whole reply under 150 words, no markdown headers, plain short paragraphs.\n\n"
        f"Transaction summary:\n{summary_text}"
    )

    try:
        # NOTE: Google has announced gemini-2.5-flash will be phased out around
        # October 2026, replaced by gemini-3.5-flash. If this stops working after
        # that date, update the model name below (check ai.google.dev/gemini-api/docs/changelog
        # for current free-tier model availability).
        response = requests.post(
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
            params={"key": api_key},
            json={"contents": [{"parts": [{"text": prompt}]}]},
            timeout=20
        )
        response.raise_for_status()
        data = response.json()
        candidates = data.get("candidates", [])
        if not candidates:
            return jsonify({'reply': "I couldn't generate insights for that period — try again, or pick a different month."})
        parts = candidates[0].get("content", {}).get("parts", [])
        reply_text = "".join(p.get("text", "") for p in parts).strip()
        if not reply_text:
            reply_text = "I couldn't generate insights right now — please try again in a moment."
        return jsonify({'reply': reply_text})
    except Exception as e:
        print("AI insights error:", e)
        return jsonify({'reply': "Something went wrong generating insights. Please try again shortly."})

@app.route('/add', methods=['POST'])
def add():
    if 'user_id' not in session:
        return redirect('/login')
        
    t_type = request.form['type']
    amount = float(request.form['amount'])
    category = request.form['category']
    date = request.form['date']
    current_user_id = session['user_id']
    
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO transactions (user_id, type, amount, category, date) VALUES (%s, %s, %s, %s, %s)", 
        (current_user_id, t_type, amount, category, date)
    )
    conn.commit()
    cur.close()
    conn.close()
    
    return redirect('/')

@app.route('/delete/<int:transaction_id>', methods=['POST'])
def delete(transaction_id):
    if 'user_id' not in session:
        return redirect('/login')

    current_user_id = session['user_id']

    try:
        conn = get_db_connection()
        cur = conn.cursor()
        # The user_id check matters: it ensures a user can only ever delete
        # their own rows, even if someone crafts a request with another id.
        cur.execute(
            "DELETE FROM transactions WHERE id = %s AND user_id = %s",
            (transaction_id, current_user_id)
        )
        conn.commit()
        cur.close()
        conn.close()
    except Exception as e:
        print("Delete failed:", e)

    # Send the user back to the month they were viewing
    month = request.form.get('month', 'all')
    if month and month != 'all':
        return redirect('/?month=' + month)
    return redirect('/')

@app.route('/reset', methods=['POST'])
def reset_transactions():
    if 'user_id' not in session:
        return redirect('/login')

    current_user_id = session['user_id']
    scope = request.form.get('scope', '')
    month = (request.form.get('month') or '').strip()

    try:
        conn = get_db_connection()
        cur = conn.cursor()
        if scope == 'month' and re.match(r'^\d{4}-\d{2}$', month):
            cur.execute(
                "DELETE FROM transactions WHERE user_id = %s AND LEFT(date, 7) = %s",
                (current_user_id, month)
            )
        elif scope == 'all':
            cur.execute(
                "DELETE FROM transactions WHERE user_id = %s",
                (current_user_id,)
            )
        conn.commit()
        cur.close()
        conn.close()
    except Exception as e:
        print("Reset failed:", e)

    return redirect('/')

# ============================================================================
# Bank SMS -> transaction
#
# Two ways to get SMS into the ledger, both using the same parser below:
#   1. Paste:   copy the bank SMS on your phone, paste it into the
#               "Paste Bank SMS" box on the dashboard. /sms/parse reads it and
#               shows a preview, /sms/add saves what you confirm.
#   2. Webhook: an SMS-forwarder app POSTs each SMS to
#               /sms-webhook?token=YOUR_SECRET  (needs SMS_WEBHOOK_TOKEN and
#               SMS_WEBHOOK_USER_ID env vars on Vercel).
# ============================================================================

import re
from datetime import datetime, timedelta

_BN_DIGITS = str.maketrans('০১২৩৪৫৬৭৮৯', '0123456789')

# Currency markers that can sit before or after an amount
_CUR = r'(?:BDT|Tk|TK|Taka|৳|টাকা|USD|AUD|INR|EUR|GBP|Rs|A\$|\$|₹|£|€)'
_NUM = r'(\d{1,3}(?:,\d{2,3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)'
_AMOUNT_BEFORE = re.compile(_CUR + r'\.?\s*:?\s*' + _NUM, re.IGNORECASE)
_AMOUNT_AFTER = re.compile(_NUM + r'\s*' + r'(?:BDT|Tk|Taka|টাকা)(?![A-Za-z])', re.IGNORECASE)

# Words just before an amount that mean "this number is NOT the transaction"
_NOT_TXN_AMOUNT = re.compile(
    r'(balance|\bbal\b|\bavl\b|available|\bfees?\b|\bcharges?\b|\bvat\b|limit|ledger|outstanding|'
    r'\bdue\b|\bmin\b|minimum|ব্যালেন্স|চার্জ|ফি)',
    re.IGNORECASE)
_IS_BALANCE = re.compile(r'(balance|\bbal\b|\bavl\b|available|ব্যালেন্স)', re.IGNORECASE)

# Keyword -> type. Earliest keyword in the message decides, after a few
# "strong" rules below. English words use word boundaries.
_CREDIT_KW = [
    r'credited', r'credit', r'received', r'receive', r'deposited', r'deposit',
    r'cash\s*-?\s*in', r'add\s+money', r'salary', r'remittance', r'inward',
    'জমা', 'পেয়েছেন', 'গৃহীত',
]
_DEBIT_KW = [
    r'debited', r'debit', r'withdrawn', r'withdrawal', r'withdraw', r'purchased', r'purchase',
    r'payment', r'paid', r'spent', r'cash\s*-?\s*out', r'send\s+money', r'sent',
    r'transferred', r'transfer', r'bill\s+pay', r'bill', r'recharge', r'top\s*-?\s*up',
    r'charged', r'pos', r'atm',
    'উত্তোলন', 'খরচ', 'কর্তন', 'কেটে', 'পরিশোধ', 'পাঠানো',
]
_STRONG_CREDIT = re.compile(
    r'\b(refund(ed)?|revers(ed|al)|cash\s*back)\b'
    r'|\b(transferred|sent|deposited|added)\s+(in)?to\s+your\s+(a/?c|account|acct|wallet)\b',
    re.IGNORECASE)


def _kw_regex(words):
    parts = []
    for w in words:
        if re.match(r'^[\x00-\x7f]+$', w):
            parts.append(r'\b' + w + r'\b')
        else:
            parts.append(re.escape(w))
    return re.compile('|'.join(parts), re.IGNORECASE)


_CREDIT_RE = _kw_regex(_CREDIT_KW)
_DEBIT_RE = _kw_regex(_DEBIT_KW)

_OTP_RE = re.compile(
    r'\b(otp|one[- ]time\s+pass(word|code)?|verification\s+code|security\s+code)\b.{0,80}?\bis\s*:?\s*\d{4,8}\b'
    r'|\b(otp|code)\s*:\s*\d{4,8}\b'
    r'|\b\d{4,8}\b\s+is\s+your\s+(otp|code|verification|one[- ]time)',
    re.IGNORECASE)
_PROMO_RE = re.compile(r'\b(offer|up\s*to|upto|enjoy|avail|win|discount|coupon|promo)\b', re.IGNORECASE)
_REAL_TXN_RE = re.compile(
    r'\b(debited|credited|received|withdrawn|successful(ly)?|deducted|transferred|txn\s*id|trx\s*id|ref)\b',
    re.IGNORECASE)

# Category rules: first match wins. These beat merchant names so the pie
# chart doesn't fill up with one slice per phone number / person.
_CATEGORY_RULES = [
    (r'\b(cash\s*-?\s*out|atm|withdraw(n|al)?)\b', 'Cash Withdrawal'),
    (r'\b(recharge|top\s*-?\s*up|airtime)\b', 'Mobile Recharge'),
    (r'\b(refund(ed)?|revers(ed|al))\b', 'Refund'),
    (r'\bcash\s*back\b', 'Cashback'),
    (r'\binterest\b', 'Interest'),
    (r'\bsalary\b', 'Salary'),
    (r'\bremittance\b', 'Remittance'),
    (r'\b(bill|electricity|desco|dpdc|wasa|titas|internet)\b', 'Bills'),
    (r'\b(mfs|transfer)[\s-]*(to\s+)?bkash\b|\bbkash\s+transfer\b', 'bKash Transfer'),
    (r'\b(mfs|transfer)[\s-]*(to\s+)?nagad\b|\bnagad\s+transfer\b', 'Nagad Transfer'),
    (r'\b(mfs|transfer)[\s-]*(to\s+)?rocket\b|\brocket\s+transfer\b', 'Rocket Transfer'),
    (r'\b(beftn|npsb|rtgs)\b', 'Bank Transfer'),
    (r'\b(send\s+money|transfer(red)?|fund\s+transfer)\b', 'Transfer'),
    (r'\b(cash\s*-?\s*in|deposit(ed)?|add\s+money)\b', 'Deposit'),
]

_MONTHS = {m: i for i, m in enumerate(
    ['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'], 1)}


def _to_float(s):
    try:
        return float(s.replace(',', ''))
    except (ValueError, AttributeError):
        return None


def _find_amounts(t):
    """Return [(position, amount, is_txn_candidate, is_balance)] in text order."""
    found = []
    seen = set()
    for rx in (_AMOUNT_BEFORE, _AMOUNT_AFTER):
        for m in rx.finditer(t):
            if m.start(1) in seen:
                continue
            seen.add(m.start(1))
            val = _to_float(m.group(1))
            if val is None:
                continue
            before = t[max(0, m.start() - 22):m.start()]
            blocked = bool(_NOT_TXN_AMOUNT.search(before))
            is_bal = bool(_IS_BALANCE.search(before))
            found.append((m.start(), val, not blocked, is_bal))
    found.sort(key=lambda x: x[0])
    return found


def _detect_type(t):
    # "credit card" / "debit card" names the card, not the direction
    clean = re.sub(r'\b(credit|debit)(\s*/\s*(credit|debit))?\s+card\b', 'card', t, flags=re.IGNORECASE)
    if _STRONG_CREDIT.search(clean):
        return 'Credit'
    has_debited = re.search(r'\b(debited|deducted|withdrawn)\b', clean, re.IGNORECASE)
    has_credited = re.search(r'\bcredited\b', clean, re.IGNORECASE)
    if has_debited and not has_credited:
        return 'Debit'
    if has_credited and not has_debited:
        return 'Credit'
    c = _CREDIT_RE.search(clean)
    d = _DEBIT_RE.search(clean)
    if c and d:
        return 'Credit' if c.start() < d.start() else 'Debit'
    if c:
        return 'Credit'
    if d:
        return 'Debit'
    return None


def _safe_date(y, mo, d):
    try:
        if y < 100:
            y += 2000
        return datetime(y, mo, d)
    except (ValueError, TypeError):
        return None


def _detect_date(t, today):
    """Find the first plausible date in the SMS. Day-first, like BD banks."""
    candidates = []

    # 08-Oct-26, 08 Oct 2026, 08/OCT/2026, 8-October-2026
    for m in re.finditer(r'\b(\d{1,2})[-/ .]([A-Za-z]{3,9})[-/ .,]*(\d{2,4})\b', t):
        mo = _MONTHS.get(m.group(2)[:3].lower())
        if mo:
            candidates.append((m.start(), _safe_date(int(m.group(3)), mo, int(m.group(1)))))
    # Oct 08, 2026
    for m in re.finditer(r'\b([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4})\b', t):
        mo = _MONTHS.get(m.group(1)[:3].lower())
        if mo:
            candidates.append((m.start(), _safe_date(int(m.group(3)), mo, int(m.group(2)))))
    # 2026-10-08
    for m in re.finditer(r'\b(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\b', t):
        candidates.append((m.start(), _safe_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))))
    # 08/10/2026, 08-10-26, 08.10.2026  (dd/mm unless that's impossible)
    for m in re.finditer(r'\b(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})\b', t):
        a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        dt = _safe_date(y, b, a) if b <= 12 else _safe_date(y, a, b)
        candidates.append((m.start(), dt))

    candidates.sort(key=lambda x: x[0])
    for _, dt in candidates:
        # ignore nonsense: far past or more than a day in the future
        if dt and (today - timedelta(days=400)) <= dt <= (today + timedelta(days=1)):
            return dt.strftime('%Y-%m-%d'), True
    return today.strftime('%Y-%m-%d'), False


def _detect_category(t, ttype):
    for pattern, name in _CATEGORY_RULES:
        if re.search(pattern, t, re.IGNORECASE):
            return name

    # Original bank format: "... from SHOP NAME.Card ..." / "from SHOP on ..."
    fm = re.search(r'from\s+([A-Z0-9 .&*/-]+?)\.?(?:Card|\s+on\b)', t, re.IGNORECASE)
    if fm and ttype == 'Debit':
        name = fm.group(1).strip()
        if name and not name.isdigit():
            return name.title()[:40]

    # "at MERCHANT" / "to MERCHANT" (debit) or "from NAME" (credit)
    prep = r'(?:at|to)' if ttype == 'Debit' else r'from'
    mm = re.search(
        r'\b' + prep + r'\s+([A-Za-z][A-Za-z0-9 .&*\'/-]{1,40}?)'
        r'(?=\s+(?:on|at|via|using|with|ref|for|from|by|is|has|successful)\b|[.,;:(]|\s*$|\s+\d)',
        t, re.IGNORECASE)
    if mm:
        name = mm.group(1).strip(" .-*")
        if name and not re.match(r'^(your|you|a/?c|account|card|the|ac|acct|mobile|wallet)\b', name, re.IGNORECASE):
            return name.title()[:40]

    return 'Income' if ttype == 'Credit' else 'Other'


def parse_bank_sms(text, today=None):
    """Read one bank / mobile-banking SMS.

    Returns {'type','amount','date','category','bank_balance','date_found'}
    or None if it doesn't look like a transaction (OTP, promo, etc.).
    """
    if not text or not text.strip():
        return None
    t = ' '.join(text.translate(_BN_DIGITS).split())  # Bangla digits -> ASCII, collapse whitespace
    if today is None:
        today = datetime.now()

    if _OTP_RE.search(t):
        return None
    if _PROMO_RE.search(t) and not _REAL_TXN_RE.search(t):
        return None

    amounts = _find_amounts(t)
    txn = next((a for a in amounts if a[2] and a[1] > 0), None)
    if not txn:
        return None

    ttype = _detect_type(t)
    if ttype is None:
        return None

    bal = next((a[1] for a in amounts if a[3] and a[0] > txn[0]), None)
    date_iso, date_found = _detect_date(t, today)

    return {
        'type': ttype,
        'amount': round(txn[1], 2),
        'date': date_iso,
        'category': _detect_category(t, ttype),
        'bank_balance': bal,
        'date_found': date_found,
    }


def split_sms_messages(text):
    """Split pasted text into individual SMS.

    Messages separated by an empty line are always separate. Inside a block,
    every line that is a complete transaction on its own starts a new
    message (so SMS pasted one-per-line work too); lines that aren't, like
    a wrapped "Balance is ..." tail, stay attached to the message above.
    """
    blocks = re.split(r'\n\s*\n', (text or '').replace('\r\n', '\n'))
    messages = []
    for block in blocks:
        lines = [ln.strip() for ln in block.split('\n') if ln.strip()]
        if not lines:
            continue
        if len(lines) == 1 or sum(1 for ln in lines if parse_bank_sms(ln)) < 2:
            messages.append(' '.join(lines))
            continue
        current = []
        for ln in lines:
            if current and parse_bank_sms(ln):
                messages.append(' '.join(current))
                current = []
            current.append(ln)
        if current:
            messages.append(' '.join(current))
    return messages


def _parse_client_date(value):
    try:
        return datetime.strptime(value, '%Y-%m-%d')
    except (TypeError, ValueError):
        return None


@app.route('/sms/parse', methods=['POST'])
def sms_parse():
    """Read pasted SMS text and return a preview. Saves nothing."""
    if 'user_id' not in session:
        return jsonify({'error': 'Not logged in'}), 401

    data = request.get_json(silent=True) or {}
    text = (data.get('text') or '')[:20000]
    # The browser sends its own local date, so "today" is Dhaka time, not
    # Vercel's UTC clock, for messages that don't contain a date.
    today = _parse_client_date(data.get('today')) or datetime.now()

    messages = split_sms_messages(text)[:50]
    items, skipped = [], []
    for msg in messages:
        parsed = parse_bank_sms(msg, today=today)
        if parsed:
            parsed['raw'] = msg[:300]
            items.append(parsed)
        else:
            skipped.append(msg[:120])

    # Flag rows that look like something already in the ledger
    if items:
        try:
            conn = get_db_connection()
            cur = conn.cursor()
            for it in items:
                cur.execute(
                    """SELECT 1 FROM transactions
                       WHERE user_id = %s AND type = %s AND amount = %s AND date = %s LIMIT 1""",
                    (session['user_id'], it['type'], it['amount'], it['date'])
                )
                it['possible_duplicate'] = cur.fetchone() is not None
            cur.close()
            conn.close()
        except Exception as e:
            print("sms-parse duplicate check failed:", e)

    return jsonify({'items': items, 'skipped': skipped})


@app.route('/sms/add', methods=['POST'])
def sms_add():
    """Save the transactions the user confirmed in the preview."""
    if 'user_id' not in session:
        return jsonify({'error': 'Not logged in'}), 401

    data = request.get_json(silent=True) or {}
    raw_items = data.get('items') or []
    if not isinstance(raw_items, list) or not raw_items:
        return jsonify({'error': 'Nothing to add.'}), 400

    rows = []
    for it in raw_items[:100]:
        if not isinstance(it, dict):
            continue
        ttype = it.get('type')
        try:
            amount = round(float(it.get('amount')), 2)
        except (TypeError, ValueError):
            amount = 0
        date = it.get('date')
        category = str(it.get('category') or '').strip()[:60] or 'Other'
        if ttype not in ('Credit', 'Debit') or amount <= 0 or not _parse_client_date(date):
            return jsonify({'error': 'One of the rows has a missing or invalid type, amount or date.'}), 400
        rows.append((session['user_id'], ttype, amount, category, date))

    try:
        conn = get_db_connection()
        cur = conn.cursor()
        for row in rows:
            cur.execute(
                "INSERT INTO transactions (user_id, type, amount, category, date) VALUES (%s, %s, %s, %s, %s)",
                row
            )
        conn.commit()
        cur.close()
        conn.close()
    except Exception as e:
        print("sms-add DB error:", e)
        return jsonify({'error': "Couldn't save right now. Please try again."}), 500

    return jsonify({'added': len(rows)})


@app.route('/sms-webhook', methods=['POST'])
def sms_webhook():
    # 1) shared-secret check — stops strangers posting fake transactions
    expected = os.environ.get('SMS_WEBHOOK_TOKEN')
    supplied = request.args.get('token') or request.headers.get('X-Token')
    if not expected or supplied != expected:
        return jsonify({'error': 'unauthorized'}), 401

    user_id = os.environ.get('SMS_WEBHOOK_USER_ID')
    if not user_id:
        return jsonify({'error': 'SMS_WEBHOOK_USER_ID not set'}), 500

    # 2) get the SMS text — accept form field, JSON, or raw body
    body = ''
    if request.form.get('message'):
        body = request.form.get('message')
    elif request.is_json:
        data = request.get_json(silent=True) or {}
        body = data.get('message', '') or data.get('text', '')
    if not body:
        body = request.get_data(as_text=True) or ''

    parsed = parse_bank_sms(body)

    # Diagnostic: log exactly what the phone forwarded, so we can see in Vercel
    # Logs whether the real SMS text is arriving (or a literal placeholder).
    print(f"SMS-WEBHOOK body={body!r} parsed={parsed}")

    if not parsed:
        # Not a transaction SMS (OTP, promo, etc.) — acknowledge so the phone
        # app stops retrying, but insert nothing. We echo back the body we saw
        # so it's visible in the forwarder's own history too.
        return jsonify({'status': 'ignored', 'received_body': body[:200]}), 200

    # 3) duplicate guard — the same SMS forwarded twice shouldn't double-count
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute(
            """SELECT id FROM transactions
               WHERE user_id = %s AND type = %s AND amount = %s AND date = %s
               AND category = %s LIMIT 1""",
            (user_id, parsed['type'], parsed['amount'], parsed['date'], parsed['category'])
        )
        if cur.fetchone():
            cur.close(); conn.close()
            return jsonify({'status': 'duplicate'}), 200

        cur.execute(
            "INSERT INTO transactions (user_id, type, amount, category, date) VALUES (%s, %s, %s, %s, %s)",
            (user_id, parsed['type'], parsed['amount'], parsed['category'], parsed['date'])
        )
        conn.commit()
        cur.close(); conn.close()
    except Exception as e:
        print("sms-webhook DB error:", e)
        return jsonify({'error': 'db'}), 500

    return jsonify({'status': 'added', 'transaction': parsed}), 200