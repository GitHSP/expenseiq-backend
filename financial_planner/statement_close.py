"""
Pay before the statement closes: the balance on that day is the one the bank
reports. A week ahead, each card's likely balance on its next closing date
(planned payments due by then taken off, a month's interest and the usual
spending added) is compared with that month's usage target (30% without one).
A tip only: it never changes a payment.
"""
from calendar import monthrange
from datetime import date, timedelta
from decimal import ROUND_UP, Decimal

D0 = Decimal("0.00")
CLOSE_SOON_DAYS = 7          # remind this many days before a card's statement closes
POST_DAYS = 3                # a payment can take this long to reach the card
MIN_CYCLE = 20               # days; a statement never closes this soon after the last one
DEFAULT_TARGET = 30          # % of the limit when the month has no target: the usual aim


def next_close(last_end, today):
    """The next closing date, on the same day of the month as the last statement
    (an estimate: banks move it a day or two)."""
    after = max(today, last_end + timedelta(days=MIN_CYCLE))
    y, m = after.year, after.month
    for _ in range(2):
        d = date(y, m, min(last_end.day, monthrange(y, m)[1]))
        if d >= after:
            return d
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return d


def _planned_by(user, closes, today):
    """{debt_id: planned payments the balance doesn't show yet that are due by its closing date}."""
    from .schedule import payments
    from .services import still_to_come_off
    out = {i: sum((a for _, a, _ in rows), D0) for i, rows in still_to_come_off(user, today).items() if i in closes}
    this_month_end = date(today.year, today.month, monthrange(today.year, today.month)[1])
    for e in payments(user, max(*closes.values(), this_month_end), today, away=False):
        debt = e["debt"]
        if debt is None or debt.id not in closes or e["ticked"]:
            continue
        in_time = e["date"] <= closes[debt.id]
        if e["date"] > this_month_end:
            if in_time:
                out[debt.id] = out.get(debt.id, D0) - e["amount"]      # amounts out are negative
        elif not in_time and debt.id in out:
            out[debt.id] += e["amount"]                                # this month's, but after it closes
    return out


def closing_soon(user, today, days=CLOSE_SOON_DAYS, target=None, everything=False):
    """Cards closing within `days` that will likely be over the target, soonest first.
    target: one % for every card instead of the month's own. everything: the ones on track too."""
    from expenses.models import Statement
    from .card_forecast import usual_spending
    from .models import Debt
    from .usage_plan import target_for
    cards, closes = [], {}
    for d in Debt.objects.filter(user=user, is_active=True, credit_limit__gt=0):
        last = Statement.objects.filter(account__debt=d).order_by("-period_end").values_list("period_end", flat=True).first()
        if last:
            day = next_close(last, today)
            if (day - today).days <= days:
                cards.append(d)
                closes[d.id] = day
    if not cards:
        return []
    planned = _planned_by(user, closes, today)
    spending, _ = usual_spending(user, cards, today)
    out = []
    for d in cards:
        day, paid = closes[d.id], planned.get(d.id, D0)
        balance = max(d.current_balance - paid, D0)
        # The Planner adds each month's interest on the 1st, so this month's is in already.
        interest = balance * d.monthly_interest_rate if (day.year, day.month) != (today.year, today.month) else D0
        s = spending.get(d.id)
        new = s["per_day"] * max((day - s["since"]).days, 0) if s else D0
        likely = balance + interest + new
        month_target = None if target is not None else target_for(user, day.replace(day=1))
        aim = target if target is not None else DEFAULT_TARGET if month_target is None else month_target
        over = max(likely - d.credit_limit * aim / 100, D0).quantize(Decimal("1"), rounding=ROUND_UP)
        if over < 1 and not everything:
            continue
        out.append({"type": "close", "label": d.name, "date": day.isoformat(), "days": (day - today).days,
                    "pay_by": max(day - timedelta(days=POST_DAYS), today).isoformat(),
                    "percent": round(float(d.current_balance / d.credit_limit * 100)),
                    "likely_percent": round(float(likely / d.credit_limit * 100), 1),
                    "target": aim, "own_target": month_target is not None,
                    "planned": paid.quantize(Decimal("0.01")), "new_spending": new.quantize(Decimal("0.01")),
                    "to_target": over})
    return sorted(out, key=lambda c: (c["date"], c["label"]))
