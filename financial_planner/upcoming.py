"""
Upcoming: every payment and paycheque from today to the end of the month (at least
two weeks ahead), on one list, with the bank balance after each one.

It reads the shared schedule (schedule.payments), the same list Cash flow, Before
payday, reminders and Aurora use, and starts from the same balance Cash flow does
(typed in from the bank app, else the latest statement). So its figures match them:
payments on a card and ones already ticked don't move the bank balance again.
This month's rows carry their checklist item, so they can be ticked here as in the
Planner. Card payments show the card's usage before and after.
"""
from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal

from .cashflow import UNDATED, build_cashflow, typed_today
from .paydates import next_payday
from .schedule import main_pay_source, payments
from .services import _generated_key
from .once import reading_facts

MIN_DAYS = 14
D0 = Decimal("0.00")


def _money(v):
    return f"{Decimal(v):.2f}"


def _pct(balance, limit):
    return round(float(balance / limit * 100), 1) if limit else None


def checklist_items(user, today):
    """This month's checklist by the schedule's keys, so a payment can be ticked where it's shown."""
    from .models import ChecklistItem
    return {_generated_key(i): i for i in ChecklistItem.objects.filter(
        monthly_plan__user=user, monthly_plan__year=today.year, monthly_plan__month=today.month)
        .select_related("recurring_item", "linked_debt")}


def item_json(it):
    return {"id": it.id, "label": it.label, "category": it.category, "amount": _money(it.amount or 0),
            "is_completed": it.is_completed, "due_day": it.due_day, "linked_debt": it.linked_debt_id}


def bank_choices(user):
    """The bank account whose typed balance starts the run (Cash flow's), or the ones
    to pick from to type one in."""
    from expenses.account_views import _main_bank
    from expenses.models import Account
    main = _main_bank(user)
    return {
        "bank_account": {"id": main.id, "name": main.name, "typed": _money(main.current_balance),
                         "updated_at": main.balance_updated_at.isoformat()} if main else None,
        "bank_accounts": [{"id": a.id, "name": a.name, "kind": a.kind} for a in Account.objects.filter(
            user=user, closed=False, kind__in=("chequing", "savings")).order_by("kind", "name")],
    }


@reading_facts()
def build_upcoming(user, today):
    end = max(date(today.year, today.month, monthrange(today.year, today.month)[1]), today + timedelta(days=MIN_DAYS))
    cf = build_cashflow(user, today=today, end=end)
    rows = payments(user, end, today, undated=UNDATED)
    main = main_pay_source(rows)
    payday = next_payday(user, today)

    items = checklist_items(user, today)

    running = Decimal(cf["start_balance"])
    lowest, lowest_date = running, today
    pay_in = typed_today(cf["typed"], today)      # today's pay is in the balance already
    card_bal = {}
    out = []
    for e in rows:
        moves = not e["by_card"] and not e["ticked"] and not (pay_in and e["income"] and e["date"] == today)
        if moves:
            running += e["amount"]
            if (payday is None or e["date"] < payday) and running < lowest:
                lowest, lowest_date = running, e["date"]
        row = {
            "date": e["date"].isoformat(), "label": e["label"], "category": e["category"],
            "amount": _money(e["amount"]), "income": e["income"],
            "payday": bool(e["income"] and e["source"] == main),
            "ticked": e["ticked"], "by_card": e["by_card"], "auto": e["auto"], "estimate": e["estimate"],
            "final": e["final"], "no_due_day": e["no_due_day"],
            "original_amount": _money(e["original_amount"]) if e.get("original_amount") else None,
            "original_currency": e.get("original_currency") or "",
            "balance_after": _money(running) if moves else None,
            "this_month": (e["date"].year, e["date"].month) == (today.year, today.month),
            "item": None, "card": None,
        }
        it = items.get(e["key"]) if row["this_month"] else None
        if it is not None:
            row["item"] = item_json(it)
        d = e["debt"]
        if d is not None and d.debt_type == "credit_card" and not e["income"]:
            before = card_bal.get(d.id, d.current_balance)
            after = before if e["ticked"] else max(before + e["amount"], D0)      # amount is negative
            card_bal[d.id] = after
            row["card"] = {"id": d.id, "name": d.name, "limit": _money(d.credit_limit or 0),
                           # ticked: the balance already has it, so only where it stands now
                           "usage_before": None if e["ticked"] else _pct(before, d.credit_limit),
                           "usage_after": _pct(after, d.credit_limit)}
        out.append(row)

    return {
        **bank_choices(user),
        "today": today.isoformat(), "end": end.isoformat(),
        "payday": payday.isoformat() if payday else None,
        "bank_now": _money(cf["start_balance"]), "balance_source": cf["balance_source"],
        "statement_date": cf["statement_date"], "stale": cf["stale"],
        "lowest_before_payday": _money(lowest), "lowest_date": lowest_date.isoformat(),
        "first_short": ({**cf["first_short"], "balance": _money(cf["first_short"]["balance"])}
                        if cf["first_short"] else None),
        "short_ahead": _short_ahead(user, today),
        "rows": out,
    }


def _short_ahead(user, today):
    """Below zero in the next 45 days (shortfall.py), for the heads-up and ways to cover it."""
    from .shortfall import check
    try:
        return check(user, today, with_options=False)["short"]
    except Exception:
        return None
