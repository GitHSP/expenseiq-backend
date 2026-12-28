"""
The payment schedule: every dated payment and paycheque from today on, worked out
once. Cash flow, Transfers to India, Before payday and Aurora all read it, so they
always agree on what's paid when.

Each month comes from the Planner (services._desired_items), the same list the
checklist is built from. Later months plan cards and loans from their balances
after the earlier months' payments, so nothing is counted twice. Payments that
have ended (their own last date, or their RD/chit/insurance's last one) are gone.
The avalanche "all surplus" row is left out: it's whatever is left, not a bill.
"""
from calendar import monthrange
from copy import copy
from datetime import date
from decimal import Decimal

from django.utils import timezone

from .services import _desired_items, _generated_key, projected_balances, recurring_end

AVALANCHE_SUFFIX = "EXTRA avalanche payment (all surplus)"   # services._desired_items' leftover row


def _leftover(key, f):
    """The avalanche 'all surplus' payment: whatever's left over, not a set bill.
    Usage-plan payments (also 'debt_extra') are planned, so they count."""
    return key[0] == "debt_extra" and f["label"].endswith(AVALANCHE_SUFFIX)


def months(start, end):
    y, m = start.year, start.month
    while date(y, m, 1) <= end:
        yield y, m
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def roll_forward(user, balances, desired):
    """Card and loan balances a month on: less that month's planned payments, plus a
    month of interest (as the Planner plans the month after next)."""
    from .models import Debt
    from .once import fact
    out = {}
    # Only the interest rates are used from these, never their balances.
    for d in fact(("debt rates", user.pk), lambda: list(Debt.objects.filter(user=user, is_active=True))):
        if d.id not in balances:
            continue
        paid = sum((f["amount"] for key, f in desired
                    if not _leftover(key, f) and f.get("linked_debt") is not None and f["linked_debt"].id == d.id),
                   Decimal("0.00"))
        b = max(balances[d.id] - paid, Decimal("0.00"))
        out[d.id] = (b + (b * d.monthly_interest_rate).quantize(Decimal("0.01"))) if d.annual_interest_rate > 0 else b
    return out


def ticked_this_month(user, today):
    """Keys of this month's Planner payments already ticked (they've left the bank)."""
    from .models import ChecklistItem
    return {_generated_key(item) for item in ChecklistItem.objects.filter(
        monthly_plan__user=user, monthly_plan__year=today.year, monthly_plan__month=today.month,
        is_completed=True).select_related("recurring_item")}


def payments(user, end, today=None, projected=True, undated="first", away=True, away_skip=None, track=None, bonuses=None):
    """Every payment and paycheque from today to `end`, in date order (pay before
    bills on the same day). Each one:
      date, label, category, amount (CAD, + in / - out), income, source (what it
      comes from), recurring_item, debt, key (the checklist's), estimate,
      no_due_day, by_card (doesn't leave the bank), ticked (paid this month),
      final (a loan's, EMI's or a payment's last one), original_amount/currency.
    Nothing is dropped here: callers skip by_card or ticked as they need.
    projected=False plans later months from today's card balances instead.
    undated: where a payment with no due day goes - "first" (the 1st, so this
    month's has passed) or "careful" (money out today or on the 1st, pay in on
    the last day: the cautious guess for a forecast).
    away: income is cut for days away on a booked trip (financial_planner/away.py);
    away_skip=(start, end) leaves out the trip being planned.
    track: a dict to fill with each month's starting debt balances {(y, m): {debt_id: CAD}}
    (None for this month: today's balances).
    bonuses: a list to fill with what happens to each bonus paycheque (bonus_hold.record)."""
    from .bonus_hold import forecast_run
    from .once import reading_afresh
    today = today or timezone.localdate()
    # Every month needs the same bills, debts and settings: each is read once per call.
    with reading_afresh(), forecast_run(today, end, projected=projected, away=away, away_skip=away_skip) as run:
        out = _payments(user, end, today, projected, undated, away, away_skip, track)
    if bonuses is not None:
        bonuses.extend(d for _, d in sorted(run["decisions"].items()))
    return out


def _payments(user, end, today, projected, undated, away, away_skip, track):
    ticked = ticked_this_month(user, today)
    out, balances, prev = [], None, None
    for y, m in months(today, end):
        if projected and (y, m) != (today.year, today.month):
            balances = projected_balances(user, today) if balances is None else roll_forward(user, balances, prev)
        desired, _ = _desired_items(user, y, m, balances)
        if track is not None:
            track[(y, m)] = dict(balances) if balances is not None else None
        prev = desired
        last = monthrange(y, m)[1]
        for key, f in desired:
            if _leftover(key, f):
                continue
            income = f["category"] == "income"
            if f["due_day"] or undated == "first":
                when = date(y, m, min(f["due_day"] or 1, last))
            elif income:
                when = date(y, m, last)
            else:
                when = max(date(y, m, 1), today)
            if when < today or when > end:
                continue
            rec = f.get("recurring_item")
            debt = f.get("linked_debt")
            # A loan or EMI's last payment: it clears what's left (from this month's
            # balance, or the projected one for later months). Cards aren't "ending".
            final = bool(debt is not None and not income and debt.debt_type != "credit_card"
                         and f["amount"] > 0 and f["amount"] >= debt.current_balance)
            if rec is not None and not income and not final:
                ends = recurring_end(rec)
                final = bool(ends and (y, m) == (ends.year, ends.month))
            out.append({
                "date": when, "label": f["label"], "category": f["category"], "income": income,
                "amount": f["amount"] if income else -f["amount"],
                "source": rec.pk if rec is not None else f["label"],
                # A copy: planning the next month changes the debt's balance (in memory).
                "recurring_item": rec, "debt": copy(debt), "key": key,
                "estimate": bool(rec is not None and (rec.average_from or rec.frequency == "varies")),
                "no_due_day": not f["due_day"],
                "by_card": bool(rec is not None and rec.paid_by_card),
                "auto": bool(f.get("is_auto_debit")),
                "ticked": (y, m) == (today.year, today.month) and key in ticked,
                "final": final, "pay_weeks": f.get("pay_weeks"),      # set when worked out from hours (pay_hours.py)
                "original_amount": f.get("original_amount"), "original_currency": f.get("original_currency") or "",
            })
    out.sort(key=lambda e: (e["date"], e["amount"] < 0, e["label"]))
    if away:
        from .away import apply
        out = apply(user, out, today, end, away_skip)
    return out


PLANNER_MONTHS = 12        # card months from the Planner itself; later ones continue the simple way


def card_months(user, cards, today, last_month):
    """The cards month by month, from the Planner's own plan (the same payments the
    checklist and Cash flow use: minimums, $50 below the statement, the usage target):
    {first-of-month: {"start": {id: bal}, "paid": {id: amount}, "after": {id: bal}}}.
    This month: today's balances less what's still to come off them. Later months:
    a month's interest on top, then that month's planned card payments.
    Covers up to PLANNER_MONTHS months; returns them in order."""
    from .bonus_hold import forecast_run
    from .once import reading_afresh
    with reading_afresh(), forecast_run(today, last_month):
        return _card_months(user, cards, today, last_month)


def _card_months(user, cards, today, last_month):
    from .services import still_to_come_off
    ids = {c.id for c in cards}
    first = date(today.year, today.month, 1)
    pending = still_to_come_off(user, today)
    start = {c.id: c.current_balance for c in cards}
    paid = {i: sum((a for _, a, _ in pending.get(i, [])), Decimal("0.00")) for i in ids}
    out = {first: {"start": start, "paid": paid, "after": {i: max(start[i] - paid[i], Decimal("0.00")) for i in ids}}}
    balances, prev, n = None, None, 1
    for y, m in months(date(*_next(today.year, today.month), 1), last_month):
        if n >= PLANNER_MONTHS:
            break
        balances = projected_balances(user, today) if balances is None else roll_forward(user, balances, prev)
        desired, _ = _desired_items(user, y, m, balances)
        prev = desired
        s = {i: balances.get(i, Decimal("0.00")) for i in ids}
        p = {i: Decimal("0.00") for i in ids}
        for key, f in desired:
            d = f.get("linked_debt")
            if d is not None and d.id in ids and not _leftover(key, f) and f["category"] in ("debt_min", "debt_extra"):
                p[d.id] += f["amount"]
        out[date(y, m, 1)] = {"start": s, "paid": p, "after": {i: max(s[i] - p[i], Decimal("0.00")) for i in ids}}
        n += 1
    return out


def _next(y, m):
    return (y + 1, 1) if m == 12 else (y, m + 1)


def main_pay_source(rows):
    """The main paycheque: the income with the biggest single amount. Tips and
    small side income aren't paydays."""
    incomes = [e for e in rows if e["amount"] > 0]
    return max(incomes, key=lambda e: e["amount"])["source"] if incomes else None


def paydays(user, start, end, today=None):
    """[(date, CAD pay)] for the main paycheque from start (or today, if later) to end."""
    rows = payments(user, end, today)
    main = main_pay_source(rows)
    out = {}
    for e in rows:
        if e["amount"] > 0 and e["source"] == main and e["date"] >= start:
            out[e["date"]] = out.get(e["date"], Decimal("0")) + e["amount"]
    return sorted(out.items())
