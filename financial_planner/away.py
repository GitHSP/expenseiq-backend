"""
Booked time off: a trip in the Citizenship record (vacation or family, with a
return date) means no income for the days away. Each paycheque, tip or other
income is cut by the share of the days it pays for that fall in the trip: tips
paid weekly during the trip stop; the paycheque that covers the week you left is
cut for those days. With paid time off (told to Aurora: "my vacation is paid")
only income from working shifts (tips, overtime, gig pay) stops.
Used by schedule.payments, so the cash flow, safe to spend, reminders and the
Upcoming screen all follow it. The Planner's items themselves are never changed.
"""
from calendar import monthrange
from contextvars import ContextVar
from datetime import timedelta
from decimal import Decimal
import re

REASONS = ("vacation", "family")
WORK_INCOME = re.compile(r"\btips?\b|gratuit|\bshifts?\b|overtime|\bgig\b|doordash|uber|skip ?the ?dishes|instacart", re.I)
STEP = {"weekly": 7, "biweekly": 14}


# A trip not booked yet, tried out (shortfall.check before booking): [(left, returned, destination)].
TRYING = ContextVar("trying_trips", default=())


def booked(user, today, end):
    """Trips (left, returned, destination) that are still ahead or under way and end by a known date."""
    from .citizen_models import Trip
    return [(t.left, t.returned, t.destination) for t in Trip.objects.filter(
        user=user, reason__in=REASONS, returned__isnull=False, returned__gte=today, left__lte=end)] + [
        t for t in TRYING.get() if t[1] >= today and t[0] <= end]


def _period(e):
    rec = e.get("recurring_item")
    days = STEP.get(getattr(rec, "frequency", "") or "")
    if days:
        return days
    d = e["date"]
    prev = d.replace(day=1) - timedelta(days=1)
    return monthrange(prev.year, prev.month)[1]                   # about a month


def apply(user, events, today, end, skip=None):
    """Cut the income in `events` (schedule.payments rows) for booked days away.
    skip: (start, end) of a trip being planned, which does its own sums."""
    trips = [t for t in booked(user, today, end) if not (skip and t[0] == skip[0] and t[1] == skip[1])]
    if not trips:
        return events
    from .vacation import unpaid_default
    unpaid = unpaid_default(user) is not False                   # unless told the time off is paid
    out = []
    for e in events:
        if e["amount"] > 0 and e.get("pay_weeks"):
            # Worked out from hours: a week whose hours were typed in already has the time
            # off in it, except for a trip only being tried out (not booked yet).
            cut = Decimal("0")
            for w in e["pay_weeks"] if unpaid else ():
                off = sum(max((min(w["end"], t[1]) - max(w["start"], t[0])).days + 1, 0)
                          for t in (trips if w["hours"] is None else [t for t in trips if t in TRYING.get()]))
                cut += w["amount"] * min(off, 7) / 7
            if cut:
                cut = min(cut.quantize(Decimal("0.01")), e["amount"])
                e = {**e, "amount": e["amount"] - cut, "away_cut": cut}
                if e["amount"] <= 0:
                    continue
        elif e["amount"] > 0 and (unpaid or WORK_INCOME.search(e["label"])):
            period = _period(e)
            first = e["date"] - timedelta(days=period - 1)
            off = sum(max((min(e["date"], back) - max(first, left)).days + 1, 0) for left, back, _ in trips)
            if off:
                cut = (e["amount"] * min(off, period) / period).quantize(Decimal("0.01"))
                e = {**e, "amount": e["amount"] - cut, "away_cut": cut}
                if e["amount"] <= 0:
                    continue
        out.append(e)
    return out
