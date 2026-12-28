"""
How much of a bonus paycheque (the third in a month) can leave the bank.

The pay on Apr 30 is April's third, but it's also the one that covers rent and the
bills of early May when the next pay is on the 14th. So before a bonus goes to the
emergency fund (or, with the fund full, to a debt), the bank balance is walked
forward with every bonus left in it: only what's above CUSHION at the lowest point
before the next payday may be moved.

No bank balance known: it can't tell, so nothing is held (None).
"""
from bisect import bisect_right
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, timedelta
from decimal import ROUND_DOWN, Decimal

CUSHION = Decimal("100")          # what's left in the bank at the lowest point
D0 = Decimal("0.00")

_keeping = ContextVar("keeping_every_bonus", default=False)      # on while walking: no bonus is moved
_run = ContextVar("bonus_run", default=None)                     # one forecast: its walk, and what it moved


def keeping_all():
    return _keeping.get()


@contextmanager
def keep_all():
    token = _keeping.set(True)
    try:
        yield
    finally:
        _keeping.reset(token)


@contextmanager
def forecast_run(today, end, **options):
    """Months planned one after another up to `end`: the balance is walked once, and a
    bonus moved in one month counts as gone in the later ones."""
    token = _run.set({"today": today, "end": end, "options": options, "moved": {}, "decisions": {}})
    try:
        yield _run.get()
    finally:
        _run.reset(token)


def _walk(user, today, end, options):
    """The balance after each day's payments, every bonus kept: {"days", "after", "opening",
    "paydays"}; None when no bank balance is known."""
    from .cashflow import opening_balance, typed_today
    from .once import reading_afresh
    from .schedule import main_pay_source, payments
    with keep_all(), reading_afresh():
        opening, source, typed, statement, _ = opening_balance(user, today)
        if source == "statement" and statement is None:
            return None
        rows = [e for e in payments(user, end, today, undated="careful", **options) if not e["by_card"] and not e["ticked"]]
    main = main_pay_source(rows)
    if typed_today(typed, today):
        rows = [e for e in rows if not (e["date"] == today and e["amount"] > 0)]
    after, running = {}, opening
    for e in rows:
        running += e["amount"]
        after[e["date"]] = running
    return {"opening": opening, "days": sorted(after), "after": after,
            "paydays": sorted({e["date"] for e in rows if e["amount"] > 0 and e["source"] == main})}


def _lowest(walk, start, until):
    """The lowest end-of-day balance from `start` to the day before `until`."""
    days = walk["days"]
    i = bisect_right(days, start)
    low = walk["after"][days[i - 1]] if i else walk["opening"]
    for d in days[i:]:
        if d >= until:
            break
        low = min(low, walk["after"][d])
    return low


def can_move(user, payday, debt_day=None):
    """(to the fund, to a debt paid on `debt_day` of that month, the next payday): the most
    that can leave the bank from the pay landing on `payday`. None when it can't tell."""
    from django.utils import timezone
    run = _run.get()
    today = run["today"] if run else timezone.localdate()
    if (payday.year, payday.month) < (today.year, today.month):
        return None                                                   # a month that's over
    needed = payday + timedelta(days=40)
    if run is None:
        walk, moved = _walk(user, today, needed, {}), D0
    else:
        if payday > run["end"] + timedelta(days=31):
            return None                                               # past the walk: too far off to tell
        if "walk" not in run:                                         # only when a bonus comes up
            run["walk"] = _walk(user, today, run["end"] + timedelta(days=72), run["options"])
        walk = run["walk"]
        moved = sum((a for d, a in run["moved"].items() if d < payday), D0)
    if walk is None:
        return None
    until = next((d for d in walk["paydays"] if d > max(payday, today)), payday + timedelta(days=14))

    def room(start):
        free = _lowest(walk, max(start, today), until) - moved - CUSHION
        return max(free, D0).quantize(Decimal("1E1"), rounding=ROUND_DOWN).quantize(D0)      # whole tens: it's an estimate
    fund = room(payday)
    return fund, (room(min(payday, debt_day)) if debt_day else fund), until


def record(payday, pay, to_fund, to_debt, held, until):
    """Remember what this run moved. `held`: kept in the bank for the bills before `until`."""
    run = _run.get()
    if run is None:
        return
    run["moved"][payday] = to_fund + to_debt
    run["decisions"][payday] = {"date": payday.isoformat(), "pay": str(pay), "to_fund": str(to_fund),
                                "to_debt": str(to_debt), "kept": str(pay - to_fund - to_debt),
                                "held_for_bills": str(held), "next_payday": until.isoformat() if until else None}
