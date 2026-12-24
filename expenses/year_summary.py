"""
One year from the uploaded statements (or, with none uploaded, what was typed in): what came in, what went out, what was kept.
The months are the ones on Accounts (monthly_summary), so the figures match.

Missing statements make a year look better or worse than it was, so each month says
whether its bank statements are all there. The average and the change from the year
before only use complete months.
"""
from collections import Counter
from decimal import Decimal

D0 = Decimal("0")
COMPLETE = 0.9          # of the month's days on a statement


def _m(v):
    return f"{Decimal(v):.2f}"


def _statuses(user, today):
    """{"2026-05": "full" | "part" | "none"}, from the bank accounts' statements. The account
    pay goes to has to cover every month; the others only between their own statements."""
    from .accounts import coverage
    from .models import Account, Statement, StatementTransaction
    accounts = list(Account.objects.filter(user=user, kind__in=("chequing", "savings")))
    statements = list(Statement.objects.filter(user=user, account__in=accounts))
    cov = coverage(accounts, statements, today)["accounts"]
    paid_into = Counter(StatementTransaction.objects.filter(user=user, account__in=accounts, kind="income")
                        .values_list("account_id", flat=True)).most_common(1)
    main = paid_into[0][0] if paid_into else (accounts[0].id if len(accounts) == 1 else None)

    def status(ym):
        got = {a.id: cov.get(a.id, {}).get(ym, 0) for a in accounts}
        if not any(got.values()):
            return "none"
        needed = [f for a, f in got.items()
                  if a == main or (cov.get(a) and min(cov[a]) < ym < max(cov[a]))] or [max(got.values())]
        return "full" if min(needed) >= COMPLETE else "part"
    return status


def _typed_in(user):
    """The months from the income and expenses typed in, for someone with no bank statements."""
    from .models import Expense, Income
    months = {}
    for model, field in ((Income, "income"), (Expense, "expenses")):
        for d, amount, category in model.objects.filter(user=user).values_list("date", "amount", "category"):
            m = months.setdefault(f"{d:%Y-%m}", {"income": D0, "expenses": D0, "categories": {}, "bank_charges": D0})
            m[field] += amount
            if field == "expenses":
                m["categories"][category] = m["categories"].get(category, D0) + amount
    return {k: {**m, "income": _m(m["income"]), "expenses": _m(m["expenses"]), "net": _m(m["income"] - m["expenses"])}
            for k, m in months.items()}


def year_summary(user, year=None, today=None):
    from .account_views import monthly_summary
    from .models import StatementTransaction
    from financial_planner.day_views import local_now
    today = today or local_now(user).date()
    typed_in = not StatementTransaction.objects.filter(user=user).exists()
    rows = _typed_in(user) if typed_in else {m["month"]: m for m in monthly_summary(user, by_category=True)["months"]}
    years = sorted({int(k[:4]) for k in rows}, reverse=True)
    try:
        year = int(year)
    except (TypeError, ValueError):
        year = None
    if year not in years:
        year = today.year if today.year in years or not years else years[0]
    # Typed in: a month with entries is complete once it's over.
    status = (lambda ym: "none" if ym not in rows else "full" if ym < f"{today:%Y-%m}" else "part") if typed_in \
        else _statuses(user, today)

    months, cats, charges = [], {}, D0
    for n in range(1, 13):
        ym = f"{year}-{n:02d}"
        future = (year, n) > (today.year, today.month)
        r = rows.get(ym)
        if r:
            charges += r["bank_charges"]
            for name, v in r["categories"].items():
                cats[name] = cats.get(name, D0) + v
        months.append({"month": ym, "status": "future" if future and not r else status(ym),
                       "income": r["income"] if r else None, "expenses": r["expenses"] if r else None,
                       "net": r["net"] if r else None})

    def total(ms, field):
        return sum((Decimal(m[field]) for m in ms if m[field] is not None), D0)

    income, expenses = total(months, "income"), total(months, "expenses")
    full = [m for m in months if m["status"] == "full"]

    # Against the year before: only months complete in both.
    both = [(m, rows.get(f"{year - 1}{m['month'][4:]}")) for m in full if status(f"{year - 1}{m['month'][4:]}") == "full"]
    compare = None
    if both:
        now, then = [m for m, _ in both], [r for _, r in both if r]
        compare = {"year": year - 1, "months": [m["month"] for m in now],
                   **{f: {"now": _m(total(now, f)), "before": _m(total(then, f))} for f in ("income", "expenses", "net")}}
    return {
        "source": "typed" if typed_in else "statements", "year": year, "years": years, "months": months,
        "income": _m(income), "expenses": _m(expenses), "net": _m(income - expenses),
        "kept_percent": round(float((income - expenses) / income * 100)) if income > 0 else None,
        "average": {f: _m(total(full, f) / len(full)) for f in ("income", "expenses", "net")} if full else None,
        "complete_months": len(full), "compare": compare,
        "categories": [{"name": k, "total": _m(v)} for k, v in sorted(cats.items(), key=lambda kv: -kv[1]) if v],
        "bank_charges": _m(charges),
    }
