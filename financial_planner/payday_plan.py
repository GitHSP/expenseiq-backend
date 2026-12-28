"""
The payday plan: what each paycheque is for. From two days before payday it's the coming
paycheque; otherwise it's the money there is until the next one.

  in the bank + pay = total
  - what's due before the next payday, and savings
  = what's left: some is held for bigger bills after that, the rest is safe to spend.

It reads the shared schedule and Cash flow's own stretches, so safe to spend is the same
as Home's. It only shows a plan: no payment is changed.
"""
from datetime import date, timedelta
from decimal import Decimal

from .cashflow import UNDATED, build_cashflow, safe_now, typed_today
from .paydates import DEBT_CATEGORIES, better_by
from .schedule import main_pay_source, payments
from .once import reading_facts

D0 = Decimal("0.00")
SHOW_EARLY = 2               # days before payday the coming paycheque's plan shows
LOOK = 100                   # days ahead: always past two paydays


def _m(v):
    return f"{Decimal(v):.2f}"


@reading_facts()
def payday_plan(user, today):
    from .models import Investment
    from .upcoming import bank_choices, checklist_items, item_json
    end = today + timedelta(days=LOOK)
    cf = build_cashflow(user, today=today, end=end)
    rows = payments(user, end, today, undated=UNDATED)
    main = main_pay_source([e for e in rows if not e["ticked"]])
    days = sorted({e["date"] for e in rows if main is not None and e["income"] and e["source"] == main})
    ahead = [d for d in days if d > today]
    if not ahead:
        return {"payday": None}
    coming = (ahead[0] - today).days <= SHOW_EARLY and len(ahead) > 1
    start, until = (ahead[0], ahead[1]) if coming else (today, ahead[0])

    pay_in = typed_today(cf["typed"], today)              # today's pay is in the balance already
    moves = lambda e: not e["by_card"] and not e["ticked"] and not (pay_in and e["income"] and e["date"] == today)
    before = [e for e in rows if e["date"] < start and moves(e)]
    bank = Decimal(cf["start_balance"]) + sum((e["amount"] for e in before), D0)
    stretch = [e for e in rows if start <= e["date"] < until]
    pays = [e for e in stretch if e["income"] and moves(e)]

    invest = set(Investment.objects.filter(user=user).exclude(recurring_item=None).values_list("recurring_item_id", flat=True))
    items = checklist_items(user, today)

    def row(e):
        it = items.get(e["key"]) if (e["date"].year, e["date"].month) == (today.year, today.month) else None
        return {"date": e["date"].isoformat(), "label": e["label"], "amount": _m(-e["amount"]), "category": e["category"],
                "better_by": better_by(e["date"]).isoformat() if e["category"] in DEBT_CATEGORIES and not e["no_due_day"] else None,
                "ticked": e["ticked"], "by_card": e["by_card"], "auto": e["auto"], "estimate": e["estimate"],
                "no_due_day": e["no_due_day"], "item": item_json(it) if it is not None else None}

    saving = lambda e: e["category"] == "savings" or (e["recurring_item"] is not None and e["recurring_item"].pk in invest)
    out = [e for e in stretch if not e["income"] and e["amount"]]
    bills, savings = [e for e in out if not saving(e)], [e for e in out if saving(e)]
    owed = lambda es: sum((-e["amount"] for e in es if moves(e)), D0)

    total = bank + sum((e["amount"] for e in pays), D0)
    left = total - owed(bills) - owed(savings)
    if coming:                       # everything safe up to and including this stretch, if none is spent before
        safe = sum((Decimal(p["safe"]) for p in cf["periods"] if p["date"] <= start.isoformat()), D0)
        held = next((p["held_for"] for p in cf["periods"] if p["date"] == start.isoformat()), None)
    else:
        safe = Decimal(safe_now(cf) or 0)
        first = cf["periods"][0] if cf["periods"] else None
        held = first["held_for"] if first and first["date"] == today.isoformat() else None
    safe = min(safe, max(left, D0))

    # The bank's lowest point in the stretch (bills can come before the rest of the pay does).
    low, low_date = bank, start
    running = bank
    for e in sorted((e for e in stretch if moves(e)), key=lambda e: (e["date"], e["amount"] < 0)):
        running += e["amount"]
        if running < low:
            low, low_date = running, e["date"]
    n = (until - start).days

    late = [i for i in items.values() if not i.is_completed and i.category != "income" and i.amount
            and i.due_day and i.due_day < today.day]
    return {
        **bank_choices(user),
        "today": today.isoformat(), "coming": coming, "payday": start.isoformat() if coming or start in days else None,
        "from": start.isoformat(), "until": until.isoformat(), "days": n,
        "balance_source": cf["balance_source"] if cf["typed"] or cf["statement_date"] else "none",
        "stale": cf["stale"], "statement_date": cf["statement_date"],
        "bank": _m(bank), "bank_today": _m(cf["start_balance"]),
        "before_payday": [row(e) for e in rows if e["date"] < start and not e["income"] and e["amount"]],
        "pays": [{"date": e["date"].isoformat(), "label": e["label"], "amount": _m(e["amount"])} for e in pays],
        "total": _m(total),
        "bills": [row(e) for e in bills], "bills_total": _m(owed(bills)),
        "savings": [row(e) for e in savings], "savings_total": _m(owed(savings)),
        "left": _m(left), "keep": _m(max(left - safe, D0)), "keep_for": held["date"] if held else None,
        "safe": _m(safe), "per_day": _m(safe / n) if n else None,
        "short": {"amount": _m(-low), "date": low_date.isoformat()} if low < 0 else None,
        "late": [{**item_json(i), "due": date(today.year, today.month, i.due_day).isoformat()}
                 for i in sorted(late, key=lambda i: i.due_day)],
        "hours_say": _hours_say(user, pays),
    }


def _hours_say(user, pays):
    """The Planner uses the usual pay, but hours were typed in for this one: what they come to."""
    from .pay_hours import load, pay_for
    hourly = load(user)
    out = []
    for e in pays:
        rec = e["recurring_item"]
        setup, weeks = hourly.get(rec.pk, (None, None)) if rec is not None else (None, None)
        if setup is None or setup.source != "planned":
            continue
        p = pay_for(rec, setup, weeks, e["date"])
        if p["entered"] and p["amount"] != e["amount"]:
            out.append({"label": e["label"], "planned": _m(e["amount"]), "expected": _m(p["amount"])})
    return out
