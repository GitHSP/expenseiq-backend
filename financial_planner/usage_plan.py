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
        out["payments"] = split_payments(cards, need)
    return out


def split_payments(cards, need):
    """What to pay each card this month so the cards come down by `need`: every
    card gets its minimum, then the rest goes to the highest interest rate first
    (never more than a card owes). Cards without a limit just get their minimum."""
    pay = {c.id: min(c.minimum_payment, c.current_balance) for c in cards}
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
             "due_day": c.due_day} for c in cards if pay[c.id] > 0]
