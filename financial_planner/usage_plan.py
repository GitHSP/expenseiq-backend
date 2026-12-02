"""
Card usage plan: a target for each month ("December 90%, January 85%,
February 80%"), and where the credit cards stand against it today: each
card's balance, limit and usage, all cards together, and how much has to
come off the cards to be under this month's target.
"""
from datetime import date
from decimal import ROUND_UP, Decimal

from django.conf import settings
from django.db import models


class UsageTarget(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="usage_targets")
    month = models.DateField()                     # the 1st of the month
    target = models.PositiveSmallIntegerField()    # % of all card limits

    class Meta:
        unique_together = ["user", "month"]
        ordering = ["month"]


def month_start(d):
    return date(d.year, d.month, 1)


def set_targets(user, targets):
    """targets: {"2026-12": 90, ...}; a target of 0 or None removes that month."""
    saved = {}
    for key, value in targets.items():
        try:
            year, month = (int(x) for x in str(key)[:7].split("-"))
            first = date(year, month, 1)
        except (TypeError, ValueError):
            raise ValueError(f"'{key}' isn't a month like 2026-12.")
        if value in (None, 0, "0", ""):
            UsageTarget.objects.filter(user=user, month=first).delete()
            continue
        try:
            pct = int(round(float(value)))
        except (TypeError, ValueError):
            raise ValueError(f"'{value}' isn't a percentage.")
        if not 1 <= pct <= 100:
            raise ValueError("A usage target is between 1 and 100%.")
        UsageTarget.objects.update_or_create(user=user, month=first, defaults={"target": pct})
        saved[first.strftime("%Y-%m")] = pct
    return saved


def card_status(user, today):
    from .models import Debt
    cards = list(Debt.objects.filter(user=user, debt_type="credit_card", is_active=True).order_by("name"))
    rows, balance, limit = [], Decimal("0"), Decimal("0")
    for c in cards:
        row = {"name": c.name, "balance": str(c.current_balance), "limit": str(c.credit_limit) if c.credit_limit else None,
               "usage_percent": float(c.utilization_percent) if c.utilization_percent is not None else None,
               "minimum_payment": str(c.minimum_payment), "due_day": c.due_day}
        rows.append(row)
        if c.credit_limit:
            balance += c.current_balance
            limit += c.credit_limit
    usage = float(round(balance / limit * 100, 1)) if limit else None
    plan = list(UsageTarget.objects.filter(user=user, month__gte=month_start(today)))
    current = next((t for t in plan if t.month == month_start(today)), None)
    out = {"cards": rows, "total_balance": str(balance), "total_limit": str(limit) if limit else None,
           "usage_percent": usage,
           "plan": [{"month": t.month.strftime("%Y-%m"), "target": t.target} for t in plan],
           "this_month_target": current.target if current else None}
    if current and limit:
        allowed = (limit * current.target / 100).quantize(Decimal("0.01"))
        need = max(balance - allowed, Decimal("0")).quantize(Decimal("1"), rounding=ROUND_UP)
        out["to_pay_off_this_month"] = str(need)
        out["on_track"] = need == 0
        out["payments"] = split_payments(cards, need, today)
    if limit:
        out["months"] = month_by_month([c for c in cards if c.credit_limit], plan, today)
    return out


def _add_months(d, n):
    y, m = divmod(d.month - 1 + n, 12)
    return date(d.year + y, m + 1, 1)


def month_by_month(cards, plan, today):
    """Each planned month, with interest: what has to come off the cards in that
    month to be under its target. This month's interest is already in the
    Planner balances (added when the month started); each later month adds one
    month of interest on what's still owed. Payments go to the highest rate
    first. An estimate: new spending isn't counted."""
    if not plan:
        return []
    targets = {t.month: t.target for t in plan}
    limit = sum((c.credit_limit for c in cards), Decimal("0"))
    bal = {c.id: c.current_balance for c in cards}
    rows, first, last = [], month_start(today), max(targets)
    m = first
    while m <= last:
        interest = Decimal("0")
        if m != first:
            for c in cards:
                i = (bal[c.id] * c.annual_interest_rate / 1200).quantize(Decimal("0.01"))
                bal[c.id] += i
                interest += i
        owed = sum(bal.values(), Decimal("0"))
        target = targets.get(m)
        pay = Decimal("0")
        if target:
            pay = max(owed - limit * target / 100, Decimal("0")).quantize(Decimal("1"), rounding=ROUND_UP)
            left = pay
            for c in sorted(cards, key=lambda c: -c.annual_interest_rate):
                p = min(left, bal[c.id])
                bal[c.id] -= p
                left -= p
        after = sum(bal.values(), Decimal("0"))
        rows.append({"month": m.strftime("%Y-%m"), "target": target, "interest_added": str(interest),
                     "pay_off": str(pay), "owed_after": str(after.quantize(Decimal("0.01"))),
                     "usage_after": float(round(after / limit * 100, 1)) if limit else None})
        m = _add_months(m, 1)
    return rows


BELOW_STATEMENT = Decimal("50")


def statement_floor(debt, today=None):
    """A card that's gone up since its last statement (Planner balance above the
    statement balance) has to come down to at least $50 below that statement on
    the next bill, interest included. What to pay for that, or None.
    The Planner adds a month's interest when each month starts. If the last
    statement is from an earlier month, the next bill's interest is already in
    the Planner balance; if a statement already came this month, the next
    bill's interest isn't added yet, so it's added here."""
    from django.utils import timezone
    from expenses.models import Statement
    today = today or timezone.localdate()
    st = (Statement.objects.filter(account__debt=debt, new_balance__isnull=False)
          .order_by("-period_end", "-id").first())
    if not st or debt.current_balance <= st.new_balance:
        return None
    pending = st.period_end >= month_start(today)
    interest = (debt.current_balance * debt.annual_interest_rate / 1200).quantize(Decimal("0.01")) if pending else Decimal("0")
    aim = max(st.new_balance - BELOW_STATEMENT, Decimal("0"))
    floor = (debt.current_balance + interest - aim).quantize(Decimal("1"), rounding=ROUND_UP)
    return {"statement_balance": st.new_balance, "statement_date": st.period_end.isoformat(),
            "interest": interest, "interest_already_in_balance": not pending, "aim": aim, "floor": floor}


def split_payments(cards, need, today=None):
    """What to pay each card this month so the cards come down by `need`: every
    card gets its minimum, then the rest goes to the highest interest rate first
    (never more than a card owes). Cards without a limit just get their minimum.
    A card that's above its last statement gets at least enough to end $50 below it."""
    floors = {c.id: statement_floor(c, today) for c in cards}
    pay = {c.id: min(max(c.minimum_payment, floors[c.id]["floor"] if floors[c.id] else 0),
                     c.current_balance + (floors[c.id]["interest"] if floors[c.id] else 0))
           for c in cards}
    left = need - sum((pay[c.id] for c in cards if c.credit_limit), Decimal("0"))
    for c in sorted((c for c in cards if c.credit_limit), key=lambda c: -c.annual_interest_rate):
        if left <= 0:
            break
        extra = min(left, c.current_balance - pay[c.id])
        pay[c.id] += extra
        left -= extra
    cards = sorted(cards, key=lambda c: -pay[c.id])            # the biggest payment first
    return [{"name": c.name, "pay": str(pay[c.id].quantize(Decimal("1"), rounding=ROUND_UP)),
             "minimum": str(c.minimum_payment), "extra": str(max(pay[c.id] - min(c.minimum_payment, c.current_balance), 0).quantize(Decimal("1"), rounding=ROUND_UP)),
             "due_day": c.due_day,
             # Why it's more than the minimum: it's gone up since the statement.
             "below_statement": {"statement_balance": str(floors[c.id]["statement_balance"]), "aim": str(floors[c.id]["aim"]),
                                 "at_least": str(floors[c.id]["floor"])} if floors[c.id] else None}
            for c in cards if pay[c.id] > 0]
