"""
"What if I don't have enough money next month?"

check(): runs the cash flow 45 days ahead; if the bank balance goes below zero,
it tries each way to cover it - on a copy, nothing saved - and says how much
each one frees by the low point and whether that's enough:
  cards_minimum  pay only the card minimums that month
  pause_fund     skip that month's deposits into the emergency fund accounts
  move_bill      pay a bill on the payday after it instead
  from_fund      move money from the emergency fund (the user does the transfer)
The first three become a MonthChange when the user picks them, and the Planner
applies it to that month only (apply_month_changes, called by _desired_items).
Booking a trip is checked first the same way (check(..., trip=...)).
"""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, timedelta
from decimal import Decimal
from .once import reading_facts

AHEAD_DAYS = 45
D0 = Decimal("0.00")
# Changes being tried (not saved): [{"year", "month", "kind", "recurring_item_id", "day"}].
TRYING = ContextVar("trying_month_changes", default=())


def _money(v):
    return str(Decimal(v).quantize(Decimal("0.01")))


def _changes_for(user, year, month):
    from .models import MonthChange
    from .once import looking_ahead, once
    rows = ([c for c in once(("month changes", user.pk), lambda: list(MonthChange.objects.filter(user=user)))
             if (c.year, c.month) == (year, month)] if looking_ahead()
            else MonthChange.objects.filter(user=user, year=year, month=month))
    saved = [{"kind": c.kind, "recurring_item_id": c.recurring_item_id, "day": c.day} for c in rows]
    return saved + [c for c in TRYING.get() if (c["year"], c["month"]) == (year, month)]


def apply_month_changes(user, year, month, desired):
    """The month's Planner items with its one-month changes applied."""
    changes = _changes_for(user, year, month)
    if not changes:
        return desired
    kinds = {c["kind"] for c in changes}
    out = list(desired)
    if "cards_minimum" in kinds:
        seen, kept = set(), []
        for key, f in out:
            debt = f.get("linked_debt")
            if debt is not None and debt.debt_type == "credit_card" and f["category"] in ("debt_min", "debt_extra"):
                if debt.id in seen:
                    continue                                   # one payment per card: the minimum
                seen.add(debt.id)
                f = {**f, "amount": min(Decimal(debt.minimum_payment), Decimal(debt.current_balance)),
                     "label": f"{debt.name} minimum payment (this month only)",
                     "original_amount": None, "original_currency": ""}
            kept.append((key, f))
        out = kept
    if "pause_fund" in kinds:
        from .models import Investment
        fund_items = set(Investment.objects.filter(user=user, is_active=True, in_emergency_fund=True)
                         .exclude(recurring_item=None).values_list("recurring_item_id", flat=True))
        out = [(k, f) for k, f in out
               if not (k[0] in ("savings", "bonus_pay")
                       or (f.get("recurring_item") is not None and f["recurring_item"].pk in fund_items))]
    for c in changes:
        if c["kind"] == "move_bill" and c.get("recurring_item_id") and c.get("day"):
            out = [(k, {**f, "due_day": c["day"], "label": f"{f['label']} (moved to the {_nth(c['day'])})"})
                   if f.get("recurring_item") is not None and f["recurring_item"].pk == c["recurring_item_id"]
                   and f["category"] != "income" else (k, f) for k, f in out]
    return out


def _nth(d):
    return f"{d}{'th' if 11 <= d % 100 <= 13 else {1: 'st', 2: 'nd', 3: 'rd'}.get(d % 10, 'th')}"


@contextmanager
def _trying(changes=(), trip=None):
    from .away import TRYING as TRIPS
    a = TRYING.set(tuple(changes))
    b = TRIPS.set((trip,) if trip else ())
    try:
        yield
    finally:
        TRYING.reset(a)
        TRIPS.reset(b)


def _run(user, today, end, changes=(), trip=None):
    from .cashflow import build_cashflow
    with _trying(changes, trip):
        return build_cashflow(user, today=today, end=end)


def saved_changes(user, today):
    from .models import MonthChange
    out = []
    for c in MonthChange.objects.filter(user=user).select_related("recurring_item"):
        if (c.year, c.month) < (today.year, today.month):
            continue
        what = (f"Pay {c.recurring_item.label} on the {_nth(c.day)}" if c.kind == "move_bill" and c.recurring_item
                else dict(MonthChange.KINDS).get(c.kind, c.kind))
        out.append({"id": c.id, "month": f"{c.year}-{c.month:02d}", "kind": c.kind, "label": what})
    return out


@reading_facts()
def check(user, today=None, trip=None, with_options=True):
    """{short: {...} | None, options: [...], changes: [...saved month changes]}.
    trip: (left, returned, destination) to try before booking it."""
    from django.utils import timezone
    today = today or timezone.localdate()
    end = today + timedelta(days=AHEAD_DAYS)
    base = _run(user, today, end, trip=trip)
    out = {"today": today.isoformat(), "until": end.isoformat(), "short": None, "options": [],
           "changes": saved_changes(user, today),
           "note": "Worked out from your Planner and today's bank balance; nothing changes until you pick one."}
    if base["balance_source"] == "statement" and base["statement_balance"] is None:
        out["no_balance"] = True                 # no balance known: it can't tell (it would start from $0)
        return out
    fs = base["first_short"]
    if not fs:
        return out
    if trip:
        out["without_trip"] = _money(_run(user, today, end)["lowest"])
    lowest = Decimal(base["lowest"])
    gap = -lowest
    when = date.fromisoformat(fs["date"])
    out["short"] = {"date": fs["date"], "label": fs["label"], "balance": _money(fs["balance"]),
                    "lowest": _money(lowest), "lowest_date": base["lowest_date"], "gap": _money(gap)}
    if not with_options:
        return out
    y, m = when.year, when.month
    month = f"{y}-{m:02d}"

    def paid_out(run):
        return -sum((Decimal(e["amount"]) for e in run["events"]
                     if e["date"].startswith(month) and Decimal(e["amount"]) < 0), Decimal("0"))

    def tried(changes, **info):
        r = _run(user, today, end, [{"year": y, "month": m, **c} for c in changes], trip)
        frees = Decimal(r["lowest"]) - lowest
        if frees <= 0:
            return None
        # frees: how much the lowest balance rises. pays_less: how much less goes out that
        # month. They differ when the low point moves to a day the change doesn't reach.
        return {**info, "month": month, "changes": changes, "frees": _money(frees),
                "pays_less": _money(max(paid_out(base) - paid_out(r), Decimal("0"))),
                "covers": Decimal(r["lowest"]) >= 0, "lowest_after": _money(r["lowest"]), "can_apply": True}

    opts = []
    o = tried([{"kind": "cards_minimum"}], kind="cards_minimum", label=f"Pay only the card minimums in {when:%B}")
    opts.append(o)
    o = tried([{"kind": "pause_fund"}], kind="pause_fund", label=f"Pause the emergency fund deposits in {when:%B}")
    opts.append(o)
    opts.append(_move_bill(user, base, when, tried))
    opts = [o for o in opts if o]
    if len(opts) >= 2 and not any(o["covers"] for o in opts):
        both = tried([c for o in opts for c in o["changes"]], kind="combined",
                     label="All of these together")
        if both:
            opts.append(both)
    from .investments import emergency_fund
    fund, _ = emergency_fund(user, today)
    if fund is not None and Decimal(fund.current_balance) > 0:
        bal = Decimal(fund.current_balance)
        take = min(gap, bal)
        opts.append({"kind": "from_fund", "label": f"Move {_money(take)} from your emergency fund to chequing before {fs['date']}",
                     "month": month, "changes": [], "frees": _money(take), "covers": take >= gap,
                     "fund_left": _money(bal - take), "can_apply": False,
                     "how": "Make the transfer yourself, then update your bank balance and the cash flow follows."})
    out["options"] = opts
    return out


def _move_bill(user, base, when, tried):
    """The bill before the low point that, paid on the next payday instead, helps most."""
    from .models import RecurringItem
    paydays = sorted({date.fromisoformat(p["date"]) for p in base["periods"] if not p.get("first")})
    best = None
    for e in base["events"]:
        d = date.fromisoformat(e["date"])
        if not (when - timedelta(days=10) <= d <= when) or Decimal(e["amount"]) >= 0 or not isinstance(e["source"], int):
            continue
        rec = RecurringItem.objects.filter(pk=e["source"], frequency="monthly", debt__isnull=True).exclude(category="income").first()
        nxt = next((p for p in paydays if p > when), None)
        if rec is None or nxt is None or (nxt.year, nxt.month) != (d.year, d.month):
            continue
        o = tried([{"kind": "move_bill", "recurring_item_id": rec.pk, "day": nxt.day}], kind="move_bill",
                  label=f"Pay {rec.label} on {nxt:%b} {nxt.day} (payday) instead of {d:%b} {d.day}",
                  recurring_item=rec.pk, day=nxt.day,
                  how="Only if the biller allows it without a late fee; check the due date first.")
        if o and (best is None or Decimal(o["frees"]) > Decimal(best["frees"])):
            best = o
    return best


def apply(user, month, changes):
    """Save the picked changes for that month (the Planner applies them)."""
    from .models import MonthChange, RecurringItem
    y, m = (int(x) for x in str(month).split("-"))
    made = 0
    for c in changes or []:
        kind = c.get("kind")
        if kind not in dict(MonthChange.KINDS):
            continue
        rec = None
        if kind == "move_bill":
            rec = RecurringItem.objects.filter(user=user, pk=c.get("recurring_item_id")).first()
            if rec is None or not (1 <= int(c.get("day") or 0) <= 31):
                continue
        _, new = MonthChange.objects.get_or_create(user=user, year=y, month=m, kind=kind, recurring_item=rec,
                                                   defaults={"day": c.get("day") if rec else None})
        made += int(new)
    return made
