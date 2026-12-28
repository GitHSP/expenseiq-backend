"""
The bank balance day by day: start from today's balance, add expected pay, take
off bills and debt payments on their dates. It shows where money gets tight.
Bills on a card don't leave the bank, so they're left out; a shared bill counts
at the amount in Recurring (the user's share), since roommates pay back the rest.
"""
from calendar import monthrange
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.utils import timezone

from .schedule import main_pay_source, months as _months, payments
from .services import _desired_items, _generated_key
from .once import reading_facts


BUFFER_DAYS = 45          # statements older than this make the starting balance a guess
SAFE_AHEAD_DAYS = 183     # safe to spend always looks this far ahead, whatever range is shown


def _start_balance(user):
    from expenses.models import Account, Statement
    total, as_of, found = Decimal("0.00"), None, False
    for acc in Account.objects.filter(user=user, kind__in=("chequing", "savings"), closed=False):
        st = Statement.objects.filter(account=acc, new_balance__isnull=False).order_by("-period_end").first()
        if st:
            found = True
            total += st.new_balance
            as_of = max(as_of, st.period_end) if as_of else st.period_end
    return (total, as_of) if found else (None, None)


def _pay_since(user, after, today):
    """The Planner's expected income due after `after` and before today: pay lands by
    itself (income isn't ticked in the Planner), so it counts as received. Today's
    is left out: the schedule every forecast adds to this balance starts with today."""
    from .bonus_hold import keep_all
    from .models import ChecklistItem
    out = []
    for y, m in _months(after, today):
        with keep_all():                         # only the pay is read here
            desired, _ = _desired_items(user, y, m)
        # Ticked by hand after all: that's counted with what's ticked, not again here.
        ticked = {_generated_key(i) for i in ChecklistItem.objects.filter(
            monthly_plan__user=user, monthly_plan__year=y, monthly_plan__month=m, category="income",
            is_completed=True).select_related("recurring_item")}
        last = monthrange(y, m)[1]
        for _key, f in desired:
            if f["category"] != "income" or not f["due_day"] or _key in ticked:
                continue
            when = date(y, m, min(f["due_day"], last))
            if after < when < today:
                out.append({"label": f["label"], "date": when.isoformat(), "amount": f["amount"]})
    return out


def _typed_balance(user, today):
    """What's in the bank by the balances typed in from the bank app (Accounts, Upcoming or
    Aurora), all accounts together: the same total as Home's Available now. Payments ticked
    and pay due since come off / go on the main account. None if no balance was typed."""
    from expenses.account_views import _main_bank, _since_update, typed_accounts
    accounts = typed_accounts(user)
    if not accounts:
        return None
    main = _main_bank(user)
    typed = sum((a.current_balance for a in accounts), Decimal("0.00"))
    if not main:                                 # two chequing accounts: nothing to estimate from
        return {"balance": typed, "typed": typed, "updated_at": max(a.balance_updated_at for a in accounts),
                "account": f"{len(accounts)} accounts", "paid_since": Decimal("0.00"),
                "received_since": Decimal("0.00"), "pay_since": []}
    since = _since_update(main, today)
    paid, received = Decimal(since["paid"]), Decimal(since["received"]) + Decimal(since["pay_total"])
    return {"balance": typed + received - paid, "typed": typed, "updated_at": main.balance_updated_at,
            "account": main.name if len(accounts) == 1 else f"{main.name} + {len(accounts) - 1} more",
            "paid_since": paid, "received_since": received, "pay_since": since["pay"]}


def opening_balance(user, today, balance=None):
    """Today's bank balance, the one every forecast starts from (Cash flow, Upcoming,
    Analytics → Insights): what the user enters, else the one typed in from the bank
    app (less ticked since, plus pay landed since), else the latest statements'.
    Returns (balance, source, typed, statement_balance, statement_date)."""
    statement_balance, as_of = _start_balance(user)
    typed = _typed_balance(user, today) if balance is None else None
    if balance is not None:
        return balance, "entered", None, statement_balance, as_of
    if typed:
        return typed["balance"], "typed", typed, statement_balance, as_of
    return statement_balance or Decimal("0.00"), "statement", None, statement_balance, as_of


def typed_today(typed, today):
    """Was the bank balance typed in today? Then today's pay is in it already."""
    if not typed:
        return False
    when = typed["updated_at"]
    when = datetime.fromisoformat(when) if isinstance(when, str) else when
    return timezone.localtime(when).date() == today


def safe_now(cf):
    """Safe to spend from today until the next paycheque. With nothing due before that
    pay, the first stretch isn't listed: it's never more than what's in the bank."""
    if not cf["periods"]:
        return None
    p = cf["periods"][0]
    if not p["first"] and p["date"] > cf["from"]:
        return max(min(Decimal(p["safe"]), Decimal(cf["opening_balance"]) - Decimal(cf["keep"])), Decimal("0.00"))
    return p["safe"]


UNDATED = "careful"       # an unpaid payment with no due day leaves today; pay with none lands on the month's last day


def pay_periods(events, opening, window_start, window_end):
    """Paycheque by paycheque: the balance just before and after each pay lands, the
    lowest and highest points until the next pay, and what's left just before it.
    The first stretch (before the first payday in the range) comes first, with no pay.
    Only the main paycheque (the income with the biggest single amount) starts a period;
    tips and other income count as money in within it."""
    periods, cur = [], None
    main = main_pay_source(events)
    is_pay = lambda e: e["amount"] > 0 and e["source"] == main
    # The main pay first on its day, so other pay landing with it belongs to the same stretch.
    events = sorted(events, key=lambda e: (e["date"], e["amount"] < 0, not is_pay(e)))

    def open_period(when, pay, label, before):
        return {"date": when, "pay": pay, "label": label, "before": before, "after": before + pay,
                "lowest": before + pay, "lowest_date": when, "highest": before + pay, "highest_date": when,
                "in": Decimal("0.00"), "out": Decimal("0.00"), "bills": 0}

    running = opening
    cur = open_period(window_start, Decimal("0.00"), None, opening)
    i = 0
    while i < len(events):
        e = events[i]
        if is_pay(e):
            # Every pay landing on the same day starts one period.
            j, pay, labels = i, Decimal("0.00"), []
            while j < len(events) and events[j]["date"] == e["date"] and is_pay(events[j]):
                pay += events[j]["amount"]
                labels.append(events[j]["label"])
                j += 1
            if cur["label"] is not None or cur["bills"] or cur["in"] or cur["date"] != e["date"]:
                cur["left"], cur["end"] = running, e["date"] - timedelta(days=1)
                periods.append(cur)
            cur = open_period(e["date"], pay, ", ".join(labels), running)
            running += pay
            i = j
            continue
        running += e["amount"]
        if e["amount"] > 0:
            cur["in"] += e["amount"]
        else:
            cur["out"] -= e["amount"]
            cur["bills"] += 1
        if running < cur["lowest"]:
            cur["lowest"], cur["lowest_date"] = running, e["date"]
        if running > cur["highest"]:
            cur["highest"], cur["highest_date"] = running, e["date"]
        i += 1
    cur["left"], cur["end"] = running, window_end
    cur["open"] = True                        # no later pay known in the run
    periods.append(cur)
    return [{**p, "date": p["date"].isoformat(), "end": p["end"].isoformat(), "lowest_date": p["lowest_date"].isoformat(),
             "highest_date": p["highest_date"].isoformat(), "first": p["label"] is None,
             "open": p.get("open", False)}
            for p in periods if p["label"] is not None or p["bills"] or p["in"]]


def add_safe_to_spend(periods, keep=Decimal("0.00")):
    """How much of each period can be spent while every later low point still stays
    at or above `keep`. Spending carries forward, so period k may use what's new:
    cap_k = the lowest of (low - keep) from k to the end, and safe_k = cap_k - cap_(k-1).
    `held_for` names the later low point that holds a period back."""
    caps, run, run_p = [], None, None
    for p in reversed(periods):
        room = Decimal(p["lowest"]) - keep
        if run is None or room < run:
            run, run_p = room, p
        caps.append((max(run, Decimal("0.00")), run_p))
    caps.reverse()
    prev = Decimal("0.00")
    for p, (cap, by) in zip(periods, caps):
        p["safe"] = max(cap - prev, Decimal("0.00"))
        own = max(Decimal(p["lowest"]) - keep - prev, Decimal("0.00"))
        p["held_for"] = ({"date": by["lowest_date"], "balance": by["lowest"]}
                         if by is not p and p["safe"] < own else None)
        prev = max(prev, cap)
    return periods


def _away(user, today, end):
    from .away import booked
    return booked(user, today, end)


def what_if_events(events, changes):
    """A what-if on the payments, never saved: changes = [{"name", "from", "to", "amount"}];
    each payment or paycheque whose label has `name`, dated from..to (either may be left
    out), gets `amount` (CAD, 0 or left out = it doesn't happen). Returns the events and
    what each change hit."""
    from datetime import date as _date
    applied = []
    for c in changes or []:
        name = str(c.get("name") or "").strip().lower()
        if not name:
            continue
        try:
            lo = _date.fromisoformat(str(c["from"])) if c.get("from") else None
            hi = _date.fromisoformat(str(c["to"])) if c.get("to") else None
            amount = Decimal(str(c["amount"])).quantize(Decimal("0.01")) if c.get("amount") not in (None, "") else Decimal("0.00")
        except (ValueError, ArithmeticError, KeyError):
            continue
        hits = []
        for e in events:
            if name in e["label"].lower() and (lo is None or e["date"] >= lo) and (hi is None or e["date"] <= hi):
                was = e["amount"]
                e["amount"] = abs(amount) if was > 0 else -abs(amount)
                e["what_if"] = True
                hits.append({"date": e["date"].isoformat(), "label": e["label"], "was": str(was), "now": str(e["amount"])})
        applied.append({"name": name, "from": c.get("from"), "to": c.get("to"), "amount": str(amount), "changed": hits})
    return [e for e in events if e["amount"] != 0], applied


@reading_facts()
def build_cashflow(user, days=60, balance=None, today=None, start=None, end=None, keep=None, what_if=None):
    """The balance is only known today, so the run always starts today; `start`/`end`
    pick the stretch to show (a start before today is treated as today). `what_if`:
    changes to try (see what_if_events); the Planner isn't changed."""
    today = today or timezone.localdate()
    end = end if end and end > today else today + timedelta(days=days)
    window_start = min(max(start or today, today), end)
    opening_today, source, typed, statement_balance, as_of = opening_balance(user, today, balance)

    # Bills well past the range still count for safe to spend, so it doesn't
    # change with the dates picked. Bills on a card don't leave the bank; what's
    # ticked this month has already left it.
    horizon = max(end, today + timedelta(days=SAFE_AHEAD_DAYS))
    events = [{k: e[k] for k in ("final", "date", "label", "category", "amount", "estimate", "no_due_day", "source")}
              for e in payments(user, horizon, today, undated=UNDATED) if not e["by_card"] and not e["ticked"]]
    if typed_today(typed, today):
        events = [e for e in events if not (e["date"] == today and e["amount"] > 0)]
    events, applied = what_if_events(events, what_if)

    # Run from today; the chosen stretch starts at window_start.
    running = opening_today
    for e in events:
        running += e["amount"]
        e["balance"] = running
    before = [e for e in events if e["date"] < window_start]
    ahead = [e for e in events if e["date"] >= window_start]
    shown = [e for e in ahead if e["date"] <= end]
    opening = before[-1]["balance"] if before else opening_today

    lowest = highest = opening
    lowest_date = highest_date = window_start
    first_short = None
    money_in = money_out = Decimal("0.00")
    for e in shown:
        if e["amount"] > 0:
            money_in += e["amount"]
        else:
            money_out -= e["amount"]
        if e["balance"] < lowest:
            lowest, lowest_date = e["balance"], e["date"]
        if e["balance"] > highest:
            highest, highest_date = e["balance"], e["date"]
        if e["balance"] < 0 and first_short is None:
            first_short = {"date": e["date"].isoformat(), "label": e["label"], "balance": e["balance"]}
    end_balance = shown[-1]["balance"] if shown else opening
    all_periods = add_safe_to_spend(pay_periods(ahead, opening, window_start, horizon), keep or Decimal("0.00"))
    tight = min(all_periods, key=lambda p: Decimal(p["lowest"])) if all_periods else None

    return {
        "today": today.isoformat(), "from": window_start.isoformat(), "end": end.isoformat(),
        "days": (end - window_start).days,
        "start_balance": opening_today,
        "opening_balance": opening,
        "entered": balance is not None,
        "balance_source": source,
        "typed": None if not typed else {
            "account": typed["account"], "typed": typed["typed"], "updated_at": typed["updated_at"].isoformat(),
            "paid_since": typed["paid_since"], "received_since": typed["received_since"], "pay_since": typed["pay_since"]},
        "statement_balance": statement_balance,
        "statement_date": as_of.isoformat() if as_of else None,
        "stale": source == "statement" and (as_of is None or (today - as_of).days > BUFFER_DAYS),
        "end_balance": end_balance,
        "money_in": money_in, "money_out": money_out,
        "lowest": lowest, "lowest_date": lowest_date.isoformat(),
        "highest": highest, "highest_date": highest_date.isoformat(),
        "first_short": first_short,
        "keep": keep or Decimal("0.00"),
        "periods": [p for p in all_periods if p["date"] <= end.isoformat()],
        "tightest": {"date": tight["lowest_date"], "balance": tight["lowest"]} if tight else None,
        "safe_ahead_to": horizon.isoformat(),
        "what_if": applied,
        "away": [{"left": l.isoformat(), "returned": r.isoformat(), "destination": d} for l, r, d in _away(user, today, end)],
        "events": [{**e, "date": e["date"].isoformat()} for e in shown],
    }
