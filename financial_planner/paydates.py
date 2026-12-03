"""
Dates for paying on time.

Card payments: pay at least 5 business days before the due date, so the
payment has posted by then (weekends skipped; holidays aren't known).

Before the next paycheque: what has to be paid between now and the next
payday, from this month's unpaid payments and next month's plan.
"""
from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal

BUSINESS_DAYS = 5
DEBT_CATEGORIES = ("debt_min", "debt_extra")


def business_days_before(d, n=BUSINESS_DAYS):
    while n:
        d -= timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d


def due_date(year, month, day):
    return date(year, month, min(day, monthrange(year, month)[1])) if day else None


def pay_by(category, year, month, day):
    """The date to pay by: 5 business days early for a card or loan payment,
    the due date for anything else."""
    d = due_date(year, month, day)
    if d is None:
        return None
    return business_days_before(d) if category in DEBT_CATEGORIES else d


def next_payday(user, today):
    """The next date pay comes in after today, from the income items in
    Payments → Set up (weekly/biweekly from their anchor date, or a day of the month)."""
    from .models import RecurringItem
    from .services import paydays
    best = None
    for rec in RecurringItem.objects.filter(user=user, is_active=True, category="income"):
        for k in range(0, 3):
            y, m = divmod(today.month - 1 + k, 12)
            y, m = today.year + y, m + 1
            if rec.frequency in ("weekly", "biweekly"):
                days = paydays(rec, y, m)
            else:
                days = [due_date(y, m, rec.due_day)] if rec.due_day else []
            later = [d for d in days if d and d > today]
            if later:
                best = min(best or later[0], later[0])
                break
    return best


def before_payday(user, today):
    """What has to be paid before the next paycheque: this month's unpaid
    payments and next month's planned ones whose pay-by date comes first."""
    from .models import MonthlyPlan
    from .services import preview_next_month
    payday = next_payday(user, today)
    if payday is None:
        return {"payday": None, "items": [], "total": "0.00", "end_of_month": False}
    rows = []
    plan = MonthlyPlan.objects.filter(user=user, year=today.year, month=today.month).first()
    if plan:
        for i in plan.checklist_items.filter(is_completed=False).exclude(category="income"):
            when = pay_by(i.category, today.year, today.month, i.due_day)
            if when and when < payday and i.amount:
                rows.append({"label": i.label, "amount": i.amount, "pay_by": when, "due": due_date(today.year, today.month, i.due_day),
                             "category": i.category, "this_month": True})
    nxt = preview_next_month(user, today)
    for r in nxt["payments"]:
        when = pay_by(r["category"], nxt["year"], nxt["month"], r["due_day"])
        if when and when < payday and r["amount"]:
            rows.append({"label": r["label"], "amount": r["amount"], "pay_by": when, "due": due_date(nxt["year"], nxt["month"], r["due_day"]),
                         "category": r["category"], "this_month": False})
    rows.sort(key=lambda r: r["pay_by"])
    total = sum((Decimal(r["amount"]) for r in rows), Decimal("0.00"))
    return {
        "payday": payday.isoformat(),
        # No pay left this month: time to look at what next month needs first.
        "end_of_month": payday.month != today.month or payday.year != today.year,
        "total": str(total),
        "items": [{**r, "amount": str(r["amount"]), "pay_by": r["pay_by"].isoformat(),
                   "due": r["due"].isoformat() if r["due"] else None} for r in rows],
    }
