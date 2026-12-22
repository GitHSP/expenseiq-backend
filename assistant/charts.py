"""
Charts in Aurora's replies. Each one is built here from the same code as the app's
pages (statements, the Planner, the card plan, Cash flow, net worth), never from
numbers the AI writes, so a chart always shows the user's real figures.

build_chart(user, kind, ...) returns a small spec the chat draws with recharts:
  {"kind", "type": "bar"|"line", "title", "x": key of the label, "series": [{"key", "name"}],
   "data": [{...}], "unit": "$"|"%", "note",
   "headline": {"label", "value" (a number in the chart's unit) or "text", "sub"}}
or None when there's nothing to draw.
"""
from datetime import date, timedelta
from decimal import Decimal

KINDS = {
    "spending_by_month": "Spending and income, month by month (from statements)",
    "spending_by_category": "One month's spending by category (from statements)",
    "debts": "What's owed on each debt now",
    "debt_payoff": "Total debt month by month until debt-free, by the Planner",
    "card_usage": "Card usage % month by month by the card plan, with the targets",
    "cash_flow": "Bank balance day by day for the next weeks (Cash flow)",
    "emergency_fund": "The emergency fund growing to its target on the real deposit dates",
    "net_worth": "Net worth month by month",
    "category_by_month": "One category's spending month by month, bank and cards (from statements)",
    "matching_by_month": "Money out to anything whose name matches some text, month by month (from statements)",
    "cards_under_90": "Each card's usage next month after the Planner's payment, and with the extra that gets it under 90%",
    "debt_plan": "One debt's balance month by month: its minimum only vs with an extra amount from a chosen month",
}
MAX_POINTS = 120


def money_text(v):
    return f"{'-' if v < 0 else ''}${abs(v):,.0f}"


def _headline(kind, spec):
    """The figure at the top of the card: the one number the chart is about."""
    rows, key = spec["data"], spec["series"][0]["key"]
    vals = [r[key] for r in rows if r.get(key) is not None]
    if not vals:
        return None
    if kind == "spending_by_month":
        return {"label": f"Spent in {rows[-1]['label']}", "value": rows[-1][key],
                "sub": f"Income {money_text(rows[-1].get('income') or 0)}"}
    if kind in ("spending_by_category", "debts"):
        return {"label": "Total spent" if kind == "spending_by_category" else "Total owed", "value": round(sum(vals), 2),
                "sub": f"{len(rows)} {'categories' if kind == 'spending_by_category' else 'debts'}"}
    if kind == "card_usage":
        return {"label": "Usage now" if spec["type"] == "line" else "Highest card", "value": vals[0] if spec["type"] == "line" else max(vals)}
    if kind == "cash_flow":
        low = min(rows, key=lambda r: r[key])
        return {"label": "Lowest balance", "value": low[key], "sub": f"on {low['label']}"}
    if kind == "net_worth":
        change = round(vals[-1] - vals[0], 2)
        return {"label": "Net worth now", "value": vals[-1],
                "sub": f"{'+' if change >= 0 else '-'}{money_text(abs(change))} since {rows[0]['label']}"}
    return None


def _f(v):
    return round(float(v or 0), 2)


def _label(ym):
    y, m = (int(x) for x in ym.split("-"))
    return date(y, m, 1).strftime("%b %y")


def _months_back(today, n):
    y, m, out = today.year, today.month, []
    for _ in range(n):
        out.append(f"{y}-{m:02d}")
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return list(reversed(out))


def spending_by_month(user, today, months=6, **_):
    from .advisor import _month_figures
    rows = []
    for ym in _months_back(today, max(2, min(int(months or 6), 12))):
        f = _month_figures(user, ym)
        rows.append({"label": _label(ym), "spent": _f(f["spent"]), "income": _f(f["income"])})
    while rows and not rows[0]["spent"] and not rows[0]["income"]:
        rows.pop(0)                                    # months before the first statement
    while rows and not rows[-1]["spent"] and not rows[-1]["income"]:
        rows.pop()                                     # months after the last statement
    if not rows:
        return None
    return {"type": "bar", "title": "Spending and income by month", "x": "label",
            "series": [{"key": "spent", "name": "Spent"}, {"key": "income", "name": "Income"}],
            "data": rows, "unit": "$", "note": "From your statements; this month is so far."}


def _trim(rows, key):
    while rows and not rows[0][key]:
        rows.pop(0)
    return rows


def category_by_month(user, today, category=None, months=12, **_):
    """A category's spending each month: bank rows plus what was bought on the cards."""
    from .advisor import _month_figures
    from .noticing import _card_categories
    if not category:
        return None
    want = str(category).strip().lower()
    rows = []
    for ym in _months_back(today, max(2, min(int(months or 12), 12))):
        bank = _month_figures(user, ym)["categories"]
        cards = _card_categories(user, ym)
        total = sum((v for c, v in bank.items() if c.lower() == want and c != "Credit card payment"), Decimal("0")) + \
                sum((v for c, v in cards.items() if c.lower() == want), Decimal("0"))
        rows.append({"label": _label(ym), "spent": _f(total)})
    rows = _trim(rows, "spent")
    if not rows or not any(r["spent"] for r in rows):
        return None
    name = str(category).strip()
    return {"type": "bar", "title": f"{name} by month", "x": "label", "series": [{"key": "spent", "name": name}],
            "data": rows, "unit": "$", "note": "From your statements (bank and cards); this month is so far.",
            "headline": {"label": "Total", "value": round(sum(r["spent"] for r in rows), 2),
                         "sub": f"over {len(rows)} months"}}


def matching_by_month(user, today, text=None, months=12, **_):
    """Money out to anything whose statement name has `text` (e.g. "remitly"), each month,
    whatever it was saved as (a transfer abroad included)."""
    from django.db.models import Q
    from expenses.models import StatementTransaction
    from .advisor import _month_bounds
    t = str(text or "").strip()
    if len(t) < 3:
        return None
    rows = []
    for ym in _months_back(today, max(2, min(int(months or 12), 12))):
        start, end = _month_bounds(ym)
        qs = StatementTransaction.objects.filter(user=user, date__range=(start, end), amount__lt=0) \
            .filter(Q(title__icontains=t) | Q(description__icontains=t))
        rows.append({"label": _label(ym), "spent": _f(sum((-x.amount for x in qs), Decimal("0")))})
    rows = _trim(rows, "spent")
    if not rows or not any(r["spent"] for r in rows):
        return None
    return {"type": "bar", "title": f"Money out to \u201c{t}\u201d by month", "x": "label",
            "series": [{"key": "spent", "name": t}], "data": rows, "unit": "$",
            "note": "Every statement row whose name matches, from all your accounts; this month is so far.",
            "headline": {"label": "Total", "value": round(sum(r["spent"] for r in rows), 2),
                         "sub": f"over {len(rows)} months"}}


def spending_by_category(user, today, month=None, **_):
    from .advisor import _month_figures
    ym = month if month and len(str(month)) >= 7 else f"{today:%Y-%m}"
    if str(month or "").lower().startswith("last"):
        last = today.replace(day=1) - timedelta(days=1)
        ym = f"{last:%Y-%m}"
    ym = str(ym)[:7]
    f = _month_figures(user, ym)
    cats = sorted(((c, v) for c, v in f["categories"].items() if v > 0), key=lambda kv: -kv[1])
    if not cats:
        return None
    top = cats[:8]
    rest = sum((v for _, v in cats[8:]), Decimal("0"))
    rows = [{"label": c, "spent": _f(v)} for c, v in top] + ([{"label": "Everything else", "spent": _f(rest)}] if rest else [])
    return {"type": "hbar", "title": f"Spending by category, {_label(ym)}", "x": "label",
            "series": [{"key": "spent", "name": "Spent"}], "data": rows, "unit": "$",
            "note": "From your statements."}


def debts(user, today, **_):
    from financial_planner.models import Debt
    ds = sorted(Debt.objects.filter(user=user, is_active=True, current_balance__gt=0), key=lambda d: -d.current_balance)
    if not ds:
        return None
    return {"type": "hbar", "title": "What you owe", "x": "label",
            "series": [{"key": "owed", "name": "Owed"}],
            "data": [{"label": d.name, "owed": _f(d.current_balance)} for d in ds], "unit": "$"}


def debt_payoff(user, today, **_):
    from financial_planner.outlook import build_outlook
    from .debt_plan import realistic
    o = build_outlook(user, today=today)
    if not o["has_debts"]:
        return None
    balances = o["scenarios"]["planner"].get("balances") or []
    if len(balances) < 2:
        return None
    r = realistic(user, today, o)
    real = r["totals"] if r else []
    n = max(len(balances), len(real))
    step = max(1, -(-n // MAX_POINTS))
    rows = []
    for i in list(range(0, n, step)) + ([n - 1] if (n - 1) % step else []):
        y, m = divmod(today.month - 1 + i, 12)
        row = {"label": date(today.year + y, m + 1, 1).strftime("%b %y"),
               "owed": _f(balances[i] if i < len(balances) else 0)}
        if real:
            row["realistic"] = _f(real[i] if i < len(real) else 0)
        rows.append(row)
    s = o["scenarios"]["planner"]
    free = date.fromisoformat(s["date"]) if s.get("date") else None
    real_text = (f"{r['date']:%b %Y}" if r["date"] else "not within 40 years") if r else None
    series = [{"key": "owed", "name": "By your Planner"}] + ([{"key": "realistic", "name": "Realistic"}] if real else [])
    return {"headline": ({"label": "Debt-free around", "text": f"{free:%b %Y}",
                          "sub": f"Realistic: {real_text}" if real_text else f"{money_text(rows[0]['owed'])} in {rows[0]['label']}"}
                         if free else {"label": f"Owed in {rows[0]['label']}", "value": rows[0]["owed"]}),
            "type": "line", "title": "Total debt: your Planner vs realistic", "x": "label",
            "series": series, "data": rows, "unit": "$",
            "realistic": ({"date": real_text, "spare_per_month": r["spare"]} if r else None),
            "note": ("Planner: its payments every month, with interest. Realistic: each debt's own payment plus only "
                     "the money really left at your actual spending; freed-up payments go to your budget and savings. "
                     "New card spending isn't counted.")}


def card_usage(user, today, **_):
    from financial_planner.usage_plan import card_status
    cs = card_status(user, today)
    months = cs.get("months") or []
    if not months:
        # No usage plan: each card's usage today.
        now = [{"label": c["name"], "usage": c["usage_percent"]} for c in cs.get("cards") or []
               if c.get("usage_percent") is not None]
        if not now:
            return None
        return {"type": "hbar", "title": "Card usage now", "x": "label", "series": [{"key": "usage", "name": "Usage"}],
                "data": sorted(now, key=lambda r: -r["usage"]), "unit": "%",
                "note": "Of each card's limit. Under 30% usually helps your credit score."}
    rows = [{"label": _label(r["month"]), "usage": r["usage_after"], "target": r.get("target")}
            for r in months[:24] if r.get("usage_after") is not None]
    if not rows:
        return None
    series = [{"key": "usage", "name": "Usage after payments"}]
    if any(r["target"] for r in rows):
        series.append({"key": "target", "name": "Target"})
    return {"type": "line", "title": "Card usage by the card plan", "x": "label", "series": series,
            "data": rows, "unit": "%", "note": "Of all your card limits together. Under 30% usually helps your credit score."}


def cards_under_90(user, today, **_):
    """Next month, card by card: usage after the Planner's payment, and with the extra
    (paid from anywhere) that gets it just under 90% of the limit."""
    from financial_planner.usage_plan import card_status
    cs = card_status(user, today) or {}
    nm = cs.get("next_month") or {}
    limits = {c["name"]: Decimal(c["limit"]) for c in cs.get("cards") or [] if c.get("limit")}
    rows = []
    for r in nm.get("cards") or []:
        limit = limits.get(r["name"])
        if not limit:
            continue
        after, extra = Decimal(r["after_planned_payments"]), Decimal(r["extra_to_get_under_90"])
        rows.append({"label": r["name"], "planner": _f(r["usage_after_planned"]),
                     "with_extra": _f((after - extra) / limit * 100), "extra": _f(extra)})
    if not rows:
        return None
    total = Decimal(nm.get("extra_to_get_all_under_90") or 0)
    month = _label(nm["month"]) if nm.get("month") else "next month"
    return {"type": "bar", "title": f"Card usage in {month}", "x": "label",
            "series": [{"key": "planner", "name": "After the Planner's payment"},
                       {"key": "with_extra", "name": "With the extra"}],
            "data": sorted(rows, key=lambda r: -r["planner"]), "unit": "%", "ref": {"value": 90, "label": "90%"},
            "headline": {"label": "Extra to get every card under 90%", "text": money_text(total) if total else "None needed",
                         "sub": ", ".join(f"{r['label']} {money_text(Decimal(str(r['extra'])))}" for r in rows if r["extra"])},
            "note": "Next month's own interest isn't included, so pay a few dollars more."}


def cash_flow(user, today, days=60, **_):
    from financial_planner.cashflow import build_cashflow
    days = max(14, min(int(days or 60), 180))
    cf = build_cashflow(user, days=days, today=today)
    events = cf.get("events") or []
    if not events:
        return None
    by_day = {}
    by_day[today.isoformat()] = _f(cf.get("opening_balance"))
    for e in events:
        d = e["date"] if isinstance(e["date"], str) else e["date"].isoformat()
        by_day[d] = _f(e["balance"])
    rows = [{"label": f"{date.fromisoformat(d):%b} {date.fromisoformat(d).day}", "balance": v}
            for d, v in sorted(by_day.items())]
    return {"type": "line", "title": f"Bank balance, next {days} days", "x": "label",
            "series": [{"key": "balance", "name": "Balance"}], "data": rows[:MAX_POINTS], "unit": "$",
            "note": "By Cash flow: your bills and paycheques on their dates."}


def emergency_fund(user, today, **_):
    from financial_planner.investments import emergency_fund as fund_of, fund_forecast
    fund, _linked = fund_of(user, today)
    if fund is None or fund.is_funded:
        return None
    f = fund_forecast(user, today)
    if not f or not f.get("path"):
        return None
    rows = [{"label": f"{date.fromisoformat(p['date']):%b} {date.fromisoformat(p['date']).day}",
             "balance": _f(p["balance"]), "target": _f(fund.target_amount)} for p in f["path"]]
    full = date.fromisoformat(f["date"])
    return {"headline": {"label": "Full around", "text": f"{full:%b} {full.day}, {full.year}",
                         "sub": f"{money_text(rows[0]['balance'])} of {money_text(rows[0]['target'])} now"},
            "type": "line", "title": "Emergency fund to its target", "x": "label",
            "series": [{"key": "balance", "name": "Fund"}, {"key": "target", "name": "Target"}],
            "data": rows[:MAX_POINTS], "unit": "$",
            "note": "On your real deposit dates, bonus paycheques included."}


def net_worth(user, today, **_):
    from financial_planner.fx import current_rates
    from financial_planner.investments import _to_cad
    from financial_planner.networth import history
    hist = history(user, today)
    if len(hist) < 2:
        return None
    rates, rows = None, []
    for h in hist:
        inv = Decimal("0")
        for cur, v in (h.get("investments") or {}).items():
            if cur != "CAD" and rates is None:
                rates = current_rates(user)
            inv += _to_cad(Decimal(str(v)), cur, rates or {}) or Decimal("0")
        rows.append({"label": _label(h["month"]),
                     "worth": _f(Decimal(str(h["banks"])) + inv - Decimal(str(h["debts"])))})
    return {"type": "line", "title": "Net worth by month", "x": "label",
            "series": [{"key": "worth", "name": "Net worth"}], "data": rows, "unit": "$",
            "note": "Investments in CAD at today's rates; some months are estimates."}


def _match_debt(debts, name):
    import re

    def tokens(text):
        return re.findall(r"[a-z]+|\d+[a-z]*", str(text).lower())
    words = [w for w in tokens(name) if w not in ("card", "the", "my", "and", "loan") or len(tokens(name)) == 1]
    hits = [d for d in debts if words and all(any(t.startswith(w) for t in tokens(d["name"])) for w in words)]
    return hits[0] if len(hits) == 1 else None


def _run_down(balance, rate, pays, extra, start_at, months_cap=360):
    """Month by month: interest, then the minimum (plus the extra from start_at on).
    Returns (balances after each month, payoff month index or None, interest paid)."""
    out, interest = [], 0.0
    for i in range(months_cap):
        if balance <= 0.005:
            return out, i - 1 if i else 0, round(interest, 2)
        charge = balance * rate / 12
        interest += charge
        balance = max(balance + charge - (pays + (extra if i >= start_at else 0)), 0.0)
        out.append(balance)
    return out, (len(out) - 1 if balance <= 0.005 else None), round(interest, 2)


def debt_plan(user, today, debt=None, start=None, extra=None, **_):
    """A plan for one debt: its balance with the minimum only, and with `extra` a month
    on top from `start` (YYYY-MM). From the Planner's balance, rate and payment."""
    from financial_planner.outlook import _debts
    if not debt:
        return None
    d = _match_debt(_debts(user), debt)
    if d is None:
        return None
    try:
        extra = float(extra) if extra not in (None, "") else 100.0
        y, m = (int(x) for x in str(start)[:7].split("-")) if start else (today.year, today.month)
        start_at = max((y - today.year) * 12 + m - today.month, 0)
    except (TypeError, ValueError):
        return None
    if extra <= 0 or d["pays"] <= 0:
        return None
    base, base_end, base_int = _run_down(d["balance"], d["rate"], d["pays"], 0, start_at)
    plan, plan_end, plan_int = _run_down(d["balance"], d["rate"], d["pays"], extra, start_at)
    n = max(len(base), len(plan))
    step = max(1, -(-n // MAX_POINTS))

    def when(i):
        yy, mm = divmod(today.month - 1 + i, 12)
        return date(today.year + yy, mm + 1, 1)
    rows = []
    for i in list(range(0, n, step)) + ([n - 1] if (n - 1) % step else []):
        rows.append({"label": when(i).strftime("%b %y"),
                     "minimum": _f(base[i] if i < len(base) else 0),
                     "with_extra": _f(plan[i] if i < len(plan) else 0)})
    start_label = when(start_at).strftime("%b %Y")
    done = when(plan_end).strftime("%b %Y") if plan_end is not None else None
    base_done = when(base_end).strftime("%b %Y") if base_end is not None else "not within 30 years"
    saved = round(base_int - plan_int, 2) if base_end is not None and plan_end is not None else None
    return {"type": "line", "title": f"{d['name']}: minimum vs {money_text(extra)} extra a month", "x": "label",
            "series": [{"key": "minimum", "name": f"Minimum only ({money_text(d['pays'])})"},
                       {"key": "with_extra", "name": f"+{money_text(extra)} from {start_label}"}],
            "data": rows, "unit": "$",
            "headline": ({"label": "Paid off around", "text": done,
                          "sub": f"Minimum only: {base_done}" + (f" · saves {money_text(saved)} interest" if saved else "")}
                         if done else {"label": f"Owed now", "value": _f(d["balance"])}),
            "plan": {"debt": d["name"], "balance": _f(d["balance"]), "rate_pct": round(d["rate"] * 100, 2),
                     "minimum": _f(d["pays"]), "extra": _f(extra), "extra_from": start_label,
                     "paid_off_with_extra": done, "paid_off_minimum_only": base_done,
                     "interest_with_extra": plan_int, "interest_minimum_only": base_int, "interest_saved": saved},
            "note": "From the Planner's balance, rate and payment, with interest. New charges aren't counted."}


BUILDERS = {"spending_by_month": spending_by_month, "spending_by_category": spending_by_category,
            "debts": debts, "debt_payoff": debt_payoff, "card_usage": card_usage, "cash_flow": cash_flow,
            "emergency_fund": emergency_fund, "net_worth": net_worth,
            "category_by_month": category_by_month, "matching_by_month": matching_by_month,
            "cards_under_90": cards_under_90, "debt_plan": debt_plan}


def build_chart(user, kind, today=None, **params):
    from django.utils import timezone
    fn = BUILDERS.get(kind)
    if fn is None:
        return None
    try:
        spec = fn(user, today or timezone.localdate(), **params)
    except Exception:                                   # a chart never breaks the reply
        import logging
        logging.getLogger(__name__).exception("Chart '%s' failed", kind)
        return None
    if not spec:
        return None
    if "headline" not in spec:
        h = _headline(kind, spec)
        if h:
            spec["headline"] = h
    return {"kind": kind, **spec}
