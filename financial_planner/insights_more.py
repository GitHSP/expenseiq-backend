"""
Analytics extras, all from data Glacier already has:

  forecast      - the bank balance day by day for the next 30 days: today's
                  balance (typed in, or the newest statement), then every
                  planned payment, debt minimum and pay day from Planner, with
                  the days it would go below zero or past the overdraft.
  interest_fees - interest and fees charged, by month and account, from the
                  statements (what the debt is actually costing).
  subscriptions - regular charges that look like subscriptions: the monthly
                  total, price increases and new ones.
  trends        - each category this month against its usual (the median of
                  the 6 months before), flagging what's well above.
  habit         - Smoke & Vape by month, and how much sooner the debts would
                  be paid off with that money on them instead.
"""
import re
from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal
from statistics import median

D0 = Decimal("0.00")
INTEREST = re.compile(r"\binterest\b", re.I)
NOT_A_CHARGE = re.compile(r"reversal|refund|rebate|credit\b|waived|adjustment", re.I)
FEE = re.compile(r"\bfees?\b|service charge|overdraft|over ?limit|\bnsf\b|non-sufficient|late (payment )?charge|"
                 r"annual fee|cash advance fee|foreign transaction|monthly plan|account fee", re.I)
SUBSCRIPTION = re.compile(r"netflix|spotify|disney|apple\.com|itunes|youtube|prime|crave|icloud|adobe|openai|chatgpt|"
                          r"claude|anthropic|patreon|audible|microsoft|xbox|playstation|google|dropbox|linkedin|"
                          r"subscription|membership|gym|fitness|goodlife|planet fitness|amazon prime", re.I)
SUBSCRIPTION_CATEGORIES = {"Subscriptions", "Entertainment", "Gym & Fitness"}


def money(v):
    return str(Decimal(v).quantize(Decimal("0.01")))


def _ym(d):
    return f"{d.year}-{d.month:02d}"


def _months_back(today, n):
    y, m = today.year, today.month
    out = []
    for _ in range(n):
        out.append(f"{y}-{m:02d}")
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return list(reversed(out))


# ── 1. Cash flow forecast ──

def _start_balance(user):
    """(balance, overdraft, where it came from) for the main bank account."""
    from expenses.account_views import _main_bank, _since_update
    from expenses.models import Account, Statement
    main = _main_bank(user)
    if main:
        since = _since_update(main)
        bal = main.current_balance + Decimal(since["received"]) - Decimal(since["paid"])
        return bal, main.overdraft_limit or D0, f"{main.name}, the balance you typed in"
    acc = Account.objects.filter(user=user, kind="chequing", closed=False).first()
    st = Statement.objects.filter(account=acc, new_balance__isnull=False).order_by("-period_end").first() if acc else None
    if st:
        return st.new_balance, acc.overdraft_limit or D0, f"{acc.name}, statement of {st.period_end:%b %d}"
    return None, D0, None


def forecast(user, today, days=30):
    from .models import ChecklistItem
    from .services import _desired_items, _generated_key
    start, overdraft, source = _start_balance(user)
    end = today + timedelta(days=days)
    done = {_generated_key(i) for i in ChecklistItem.objects.filter(
        monthly_plan__user=user, monthly_plan__year=today.year, monthly_plan__month=today.month,
        is_completed=True).select_related("recurring_item")}
    events, undated = [], set()
    y, m = today.year, today.month
    while date(y, m, 1) <= end:
        desired, _ = _desired_items(user, y, m)
        last = monthrange(y, m)[1]
        for key, f in desired:
            if key[0] == "debt_extra":
                continue                                   # the extra payment is up to the user
            if (y, m) == (today.year, today.month) and key in done:
                continue                                   # already paid (ticked)
            rec = f.get("recurring_item")
            if rec is not None and getattr(rec, "paid_by_card", False):
                continue                                   # on a card: not from the bank today
            income = f["category"] == "income"
            if f.get("due_day"):
                when = date(y, m, min(f["due_day"], last))
            else:
                # No date set: be careful - money out at the start of the month, in at the end.
                when = date(y, m, last) if income else max(date(y, m, 1), today if (y, m) == (today.year, today.month) else date(y, m, 1))
                undated.add(f["label"])
            if today <= when <= end:
                sign = 1 if income else -1
                events.append({"date": when, "label": f["label"], "amount": Decimal(f["amount"] or 0) * sign})
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    events.sort(key=lambda e: (e["date"], -e["amount"]))      # pay before bills on the same day

    bal = start if start is not None else D0
    points, lows, by_day = [], [], {}
    for e in events:
        by_day.setdefault(e["date"], []).append(e)
    lowest = (bal, today)
    for i in range(days + 1):
        d = today + timedelta(days=i)
        for e in by_day.get(d, []):
            bal += e["amount"]
        points.append({"date": d.isoformat(), "balance": money(bal)})
        if bal < lowest[0]:
            lowest = (bal, d)
        if bal < 0 and (not lows or lows[-1]["date"] != d.isoformat()):
            lows.append({"date": d.isoformat(), "balance": money(bal), "past_overdraft": bal < -overdraft})
    return {
        "known_start": start is not None,
        "source": source,
        "start": money(start if start is not None else D0),
        "overdraft": money(overdraft),
        "points": points,
        "events": [{"date": e["date"].isoformat(), "label": e["label"], "amount": money(e["amount"])} for e in events],
        "lowest": {"date": lowest[1].isoformat(), "balance": money(lowest[0])},
        "below_zero": lows[:5],
        "past_overdraft": any(l["past_overdraft"] for l in lows),
        "no_date": sorted(undated),
    }


# ── 2. Interest and fees ──

def interest_fees(user, today, months=12):
    from expenses.models import StatementTransaction
    keys = _months_back(today, months)
    first = date.fromisoformat(keys[0] + "-01")
    rows = {}
    totals = {k: {"interest": D0, "fees": D0} for k in keys}
    for tx in StatementTransaction.objects.filter(user=user, amount__lt=0, date__gte=first).select_related("account"):
        text = tx.description or ""
        if NOT_A_CHARGE.search(text):
            continue
        kind = "interest" if INTEREST.search(text) else "fees" if FEE.search(text) else None
        if not kind:
            continue
        k = _ym(tx.date)
        if k not in totals:
            continue
        totals[k][kind] += -tx.amount
        acc = tx.account.name if tx.account_id else "Other"
        r = rows.setdefault(acc, {"account": acc, "interest": D0, "fees": D0})
        r[kind] += -tx.amount
    this_year = [k for k in keys if k.startswith(str(today.year))]
    year_total = sum((totals[k]["interest"] + totals[k]["fees"] for k in this_year), D0)
    return {
        "months": [{"month": k, "interest": money(totals[k]["interest"]), "fees": money(totals[k]["fees"])} for k in keys],
        "by_account": sorted(({"account": r["account"], "interest": money(r["interest"]), "fees": money(r["fees"]),
                               "total": money(r["interest"] + r["fees"])} for r in rows.values()),
                             key=lambda r: -Decimal(r["total"])),
        "this_year": money(year_total),
        "total": money(sum((t["interest"] + t["fees"] for t in totals.values()), D0)),
    }


# ── 3. Subscriptions ──

def subscriptions(user, today):
    from django.db.models import Max
    from expenses.accounts import find_recurring
    from expenses.models import Account, Statement, StatementTransaction
    from expenses.statement_import import EXPENSE_RULES, _match
    from .reminders import NEW_CHARGE_DAYS, PRICE_UP
    txs = list(StatementTransaction.objects.filter(user=user, amount__lt=0))
    ends = dict(Statement.objects.filter(user=user).values("account").annotate(end=Max("period_end"))
                .values_list("account", "end"))
    accounts = dict(Account.objects.filter(user=user).values_list("id", "name"))
    per_month = {"monthly": Decimal(1), "yearly": Decimal(1) / 12, "weekly": Decimal(52) / 12, "biweekly": Decimal(26) / 12}
    items, total = [], D0
    for it in find_recurring(txs, ends, lambda tx: tx.category or _match(EXPENSE_RULES, tx.description, "Other")):
        if it["status"] != "active" or it["own_transfer"] or it["frequency"] not in per_month:
            continue
        if not (SUBSCRIPTION.search(it["name"]) or it.get("category") in SUBSCRIPTION_CATEGORIES):
            continue
        occ = it["occurrences"]
        last = Decimal(occ[-1]["amount"])
        before = sorted(Decimal(o["amount"]) for o in occ[:-1])
        usual = before[len(before) // 2] if before else None
        monthly = last * per_month[it["frequency"]]
        total += monthly
        items.append({
            "name": it["name"], "amount": money(last), "frequency": it["frequency"], "monthly": money(monthly),
            "last_date": it["last_date"], "next_date": it.get("next_date"),
            "account": ", ".join(accounts.get(a, "") for a in it.get("account_ids", [])),
            "went_up_from": money(usual) if usual and last - usual >= max(usual * PRICE_UP, Decimal("1")) else None,
            "new": (today - date.fromisoformat(it["first_date"])).days <= NEW_CHARGE_DAYS,
        })
    items.sort(key=lambda r: -Decimal(r["monthly"]))
    return {"items": items, "monthly_total": money(total), "yearly_total": money(total * 12)}


# ── 4. Category trends ──

def trends(user, today, months=7):
    from expenses.models import Expense
    from .outlook import last_full_month
    # The latest month the statements fully cover (this month is often half uploaded).
    latest = last_full_month(user, today) or _ym(today)
    ly, lm = (int(x) for x in latest.split("-"))
    ref = date(ly, lm, monthrange(ly, lm)[1]) if latest != _ym(today) else today
    keys = _months_back(ref, months)                        # 6 before + that month
    first = date.fromisoformat(keys[0] + "-01")
    by = {}
    for e in Expense.objects.filter(user=user, date__gte=first, date__lte=ref).values("category", "date", "amount"):
        k = _ym(e["date"])
        by.setdefault(e["category"], {}).setdefault(k, D0)
        by[e["category"]][k] += e["amount"]
    out = []
    now_k = keys[-1]
    # Part-way through the current month, show where it's heading; a past month is complete.
    day_share = (Decimal(today.day) / Decimal(monthrange(today.year, today.month)[1])) if ref == today else Decimal(1)
    # Only months with any spending recorded count toward "usual" (before the first
    # statements, a month just looks empty).
    covered = [k for k in keys[:-1] if any(m.get(k, D0) > 0 for m in by.values())]
    for cat, months_ in by.items():
        before = [months_.get(k, D0) for k in covered]
        usual = Decimal(median(before)) if before and any(before) else D0
        now = months_.get(now_k, D0)
        pace = (now / day_share) if day_share > 0 else now        # where the month is heading
        out.append({
            "category": cat, "this_month": money(now), "usual": money(usual), "pace": money(pace),
            "months": [{"month": k, "amount": money(months_.get(k, D0))} for k in keys],
            "above": len(covered) >= 2 and usual > 0 and pace > usual * Decimal("1.3") and pace - usual >= 50,
        })
    out.sort(key=lambda r: (not r["above"], -Decimal(r["usual"]) - Decimal(r["this_month"])))
    return {"month": now_k, "months": keys, "months_compared": len(covered), "categories": out[:12], "day_share": float(round(day_share, 2))}


# ── 5. Habit cost ──

def habit(user, today, category="Smoke & Vape"):
    from expenses.models import Expense
    from .outlook import build_outlook
    keys = _months_back(today, 12)
    first = date.fromisoformat(keys[0] + "-01")
    by = {k: D0 for k in keys}
    for e in Expense.objects.filter(user=user, category=category, date__gte=first, date__lte=today).values("date", "amount"):
        by[_ym(e["date"])] += e["amount"]
    # The 6 months up to the latest one the statements fully cover.
    from .outlook import last_full_month
    latest = last_full_month(user, today)
    upto = keys.index(latest) if latest in keys else len(keys) - 2
    last6 = sum((by[k] for k in keys[max(upto - 5, 0):upto + 1]), D0)
    per_month = last6 / 6 if last6 else D0
    sooner = None
    if per_month >= 10:
        o = build_outlook(user, today=today, whatif_extra=float(per_month))
        base, what = o["scenarios"].get("planner", {}), o.get("whatif") or {}
        if base.get("months") and what.get("months"):
            sooner = {"months": base["months"] - what["months"], "debt_free": what.get("date"),
                      "interest_saved": money(Decimal(str(base.get("interest") or 0)) - Decimal(str(what.get("interest") or 0)))}
    return {"category": category, "months": [{"month": k, "amount": money(by[k])} for k in keys],
            "last_6_months": money(last6), "per_month": money(per_month), "per_year": money(per_month * 12),
            "if_on_debt": sooner}


def build(user, today):
    return {"forecast": forecast(user, today), "interest_fees": interest_fees(user, today),
            "subscriptions": subscriptions(user, today), "trends": trends(user, today), "habit": habit(user, today)}
