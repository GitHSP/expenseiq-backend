# assistant/noticing.py
#
# What Aurora notices on her own, beyond the alerts (advisor.get_alerts covers
# price rises, new charges, fees, cards near their limit, payments due and
# budgets): a category well above the user's usual, good news worth saying,
# months with nothing spent on themselves, and goals with a date coming up.
# Read-only; shown when the chat opens, in the morning brief and in the whole picture.

from datetime import date, timedelta
from decimal import Decimal

from expenses.models import Account, Statement, StatementTransaction

D0 = Decimal("0")

# Spending on the user themselves: clothes, personal care, fun.
PERSONAL = ("Clothing & Shopping", "Shopping", "Entertainment", "Personal Care & Beauty")
NOT_COMPARED = {"Credit card payment", "Transfers to People", "Loan & BNPL Payments", "Housing", "Insurance",
                "Uncategorised", "Other", "Immigration", "Abroad Expense"}


def _money(v):
    return str(Decimal(v).quantize(Decimal("0.01")))


def _label(ym):
    """'2026-09' -> 'September 2026'."""
    y, m = (int(x) for x in ym.split("-"))
    return f"{date(y, m, 1):%B} {y}"


def _ym(d):
    return f"{d.year}-{d.month:02d}"


def _back(ym, n=1):
    y, m = (int(x) for x in ym.split("-"))
    m -= n
    while m < 1:
        y, m = y - 1, m + 12
    return f"{y}-{m:02d}"


def last_full_month(user):
    """The newest month the statements cover in full (the month of the latest
    transaction, unless it's early in that month), or None."""
    last = StatementTransaction.objects.filter(user=user).order_by("-date").values_list("date", flat=True).first()
    if not last:
        return None
    return _ym(last) if last.day >= 25 else _back(_ym(last))


def _card_categories(user, ym):
    """What was bought on the cards that month, by category (refunds taken off;
    interest and fees left out)."""
    from collections import defaultdict
    from expenses.income_policy import is_charge
    from .advisor import _month_bounds
    from .insights import _rows
    start, end = _month_bounds(ym)
    cats = defaultdict(lambda: D0)
    for r in _rows(user, start, end):
        if r["account_kind"] != "credit_card" or r["transfer"]:
            continue
        if is_charge(f"{r['title']} {r['description']}"):
            continue
        if r["amount"] > 0 and r["kind"] != "card":       # a payment to the card, not a refund
            continue
        cats[r["category"] or "Uncategorised"] -= r["amount"]
    return {c: v for c, v in cats.items() if v > 0}


def spending_months(user, months=4):
    """[(month, figures)] for the latest full month and the ones before it, newest first;
    only months with spending in them. figures["where"]: where the money went by
    category - the bank's own spending (less the card payments) plus what was bought
    on the cards, so a card purchase is counted under its own category, once."""
    from .advisor import _month_figures
    latest = last_full_month(user)
    if not latest:
        return []
    out = []
    for i in range(months):
        ym = _back(latest, i)
        f = _month_figures(user, ym)
        if f["spent"] > 0 or f["income"] > 0:
            where = {c: v for c, v in f["categories"].items() if c != "Credit card payment"}
            for c, v in _card_categories(user, ym).items():
                where[c] = where.get(c, D0) + v
            f["where"] = where
            out.append((ym, f))
    return out


def _category_notes(months):
    """A category well above the usual (latest month vs the average of the ones before), and
    spending clearly below the usual (good news)."""
    if len(months) < 3:
        return []
    (ym, cur), before = months[0], months[1:]
    notes = []
    for cat, value in sorted(cur["where"].items(), key=lambda kv: -kv[1]):
        if cat in NOT_COMPARED:
            continue
        usual = sum((f["where"].get(cat, D0) for _, f in before), D0) / len(before)
        if usual >= 30 and value >= usual * Decimal("1.3") and value - usual >= 50:
            notes.append({"type": "above_usual", "severity": "warning", "month": ym, "category": cat,
                          "spent": _money(value), "usual": _money(usual),
                          "title": f"{cat} is higher than usual",
                          "detail": f"${_money(value)} in {_label(ym)}; you usually spend about ${_money(usual)} a month."})
    usual_total = sum((f["spent"] for _, f in before), D0) / len(before)
    if usual_total > 0 and cur["spent"] <= usual_total * Decimal("0.9") and usual_total - cur["spent"] >= 100:
        notes.append({"type": "spent_less", "severity": "good", "month": ym,
                      "spent": _money(cur["spent"]), "usual": _money(usual_total),
                      "title": "You spent less than usual",
                      "detail": f"${_money(cur['spent'])} in {_label(ym)}, about ${_money(usual_total - cur['spent'])} "
                                f"below your usual ${_money(usual_total)}."})
    return notes[:3]


def _personal_note(user, months):
    """Nothing spent on themselves for months, and no budget or Planner item for it."""
    if len(months) < 3:
        return None
    total = sum((f["where"].get(c, D0) for _, f in months for c in PERSONAL), D0)
    if total >= 30 * len(months):
        return None
    from expenses.models import SpendingBudget
    from financial_planner.models import RecurringItem
    words = ("personal", "fun", "clothes", "clothing", "treat", "allowance", "pocket", "me money")
    planned = any(w in r.lower() for r in RecurringItem.objects.filter(user=user, is_active=True)
                  .exclude(category="income").values_list("label", flat=True) for w in words)
    budgeted = SpendingBudget.objects.filter(user=user, category__in=PERSONAL).exists()
    if planned or budgeted:
        return None
    return {"type": "nothing_for_you", "severity": "info", "months": [ym for ym, _ in months],
            "spent_on_yourself": _money(total),
            "title": "Nothing set aside for yourself",
            "detail": f"About ${_money(total)} on clothes, personal care and fun over the last {len(months)} months. "
                      "A small monthly amount for yourself keeps the plan going."}


def _cards_down(user):
    """Cards owing clearly less on their latest statement than on the one before (good news)."""
    drop, names = D0, []
    for a in Account.objects.filter(user=user, kind="credit_card"):
        last_two = list(Statement.objects.filter(account=a, new_balance__isnull=False)
                        .order_by("-period_end", "-id").values_list("new_balance", flat=True)[:2])
        if len(last_two) == 2 and last_two[1] - last_two[0] > 0:
            drop += last_two[1] - last_two[0]
            names.append(a.name)
    if drop < 100:
        return None
    return {"type": "cards_down", "severity": "good", "down_by": _money(drop), "cards": names,
            "title": "Your cards are coming down",
            "detail": f"${_money(drop)} less owed on the latest statements than the ones before ({', '.join(names)})."}


def _goal_notes(user, today):
    """Goals with a date in the next 3 months that aren't reached yet."""
    from financial_planner.models import SavingsGoal
    notes = []
    for g in SavingsGoal.objects.filter(user=user, target_date__isnull=False,
                                        target_date__gte=today, target_date__lte=today + timedelta(days=92)):
        if g.saved >= g.target:
            continue
        weeks = max((g.target_date - today).days // 7, 0)
        pct = int(g.saved / g.target * 100) if g.target else 0
        notes.append({"type": "goal_soon", "severity": "info", "goal": g.name, "saved": _money(g.saved),
                      "target": _money(g.target), "target_date": g.target_date.isoformat(), "weeks_left": weeks,
                      "title": f"{g.name}: {weeks} week{'' if weeks == 1 else 's'} to go",
                      "detail": f"${_money(g.saved)} of ${_money(g.target)} saved ({pct}%), "
                                f"${_money(g.target - g.saved)} still to go by {g.target_date:%b} {g.target_date.day}."})
    return notes


def noticed(user, today=None, months=None):
    """Everything Aurora would bring up on her own, good news included."""
    today = today or date.today()
    months = spending_months(user) if months is None else months
    parts = [lambda: _category_notes(months), lambda: [_personal_note(user, months)],
             lambda: [_cards_down(user)], lambda: _goal_notes(user, today)]
    out = []
    for part in parts:
        try:
            out += [n for n in part() if n]
        except Exception:                      # one part failing never hides the others
            continue
    order = {"warning": 0, "info": 1, "good": 2}
    return sorted(out, key=lambda n: order.get(n["severity"], 3))
