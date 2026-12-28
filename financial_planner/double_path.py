"""
Double minimums, month by month: what the Planner itself will ask for until every
debt is gone. The same months as the checklist, Cash flow and Forecast
(services._desired_items), so Analytics' debt plan can't
show a different plan from the one being followed.

Shaped like outlook.simulate's result, plus `parts`: for next month's payment, how much
is the debt's own payment, how much is doubling it, and how much is the leftover.
"""
from datetime import date
from decimal import Decimal

from .once import reading_once

D0 = Decimal("0.00")
MAX_MONTHS = 240           # 20 years; also stops sooner when the debts aren't coming down


def _spread(user, desired, balances, paid, extra):
    """Extra money a month (what if): the debt that gets the leftover, then highest rate."""
    from .models import Debt
    from .usage_plan import leftover_debt
    picked = leftover_debt(user)
    debts = sorted(Debt.objects.filter(user=user, is_active=True, id__in=list(balances)),
                   key=lambda d: (not (picked and d.id == picked.id), d.avalanche_order, -d.annual_interest_rate))
    for d in debts:
        put = min(extra, balances[d.id] - paid.get(d.id, D0))
        if put <= 0:
            continue
        paid[d.id] = paid.get(d.id, D0) + put
        extra -= put
        desired = desired + [(("debt_extra", d.id), {"label": "What if", "amount": put, "category": "debt_extra",
                                                     "linked_debt": d})]
    return desired


def planner_path(user, today, extra=0, lump=0):
    with reading_once():
        return _path(user, today, extra, lump)


def _path(user, today, extra, lump):
    from datetime import timedelta
    from .bonus_hold import forecast_run
    with forecast_run(today, today + timedelta(days=730)):
        return _walk_path(user, today, extra, lump)


def _walk_path(user, today, extra, lump):
    from .models import Debt
    from .services import _desired_items, projected_balances

    info = {d.id: d for d in Debt.objects.filter(user=user, is_active=True, current_balance__gt=0)}
    rates = {i: d.monthly_interest_rate if d.annual_interest_rate > 0 else D0 for i, d in info.items()}
    balances = {i: b for i, b in projected_balances(user, today).items() if i in info}
    extra, lump = Decimal(str(extra or 0)).quantize(D0), Decimal(str(lump or 0)).quantize(D0)
    if lump > 0:                                      # a one-time payment now, as outlook.with_lump
        for i in sorted(info, key=lambda i: (info[i].avalanche_order, -info[i].annual_interest_rate)):
            put = min(lump, balances[i])
            balances[i] -= put
            lump -= put
    # projected_balances already has next month's interest in it.
    interest = {i: float(b - b / (1 + rates[i])) for i, b in balances.items()}
    finish, history, first, parts, unused = {}, [], {}, {}, D0
    y, m = today.year, today.month
    month = 0
    for month in range(1, MAX_MONTHS + 1):
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        desired, _ = _desired_items(user, y, m, balances)
        paid = {}
        for _, f in desired:
            d = f.get("linked_debt")
            if d is not None and d.id in balances and f["category"] in ("debt_min", "debt_extra"):
                paid[d.id] = min(paid.get(d.id, D0) + f["amount"], balances[d.id])
        if extra > 0:
            desired = _spread(user, desired, balances, paid, extra)
        if month == 1:
            # Money next month's plan doesn't use (it stays in the bank).
            unused = sum((f["amount"] if f["category"] == "income" else -f["amount"] for _, f in desired), D0)
            first = {i: float(paid.get(i, D0)) for i in info}
            for i, d in info.items():
                pay = paid.get(i, D0)
                own = min(d.minimum_payment, pay)
                card = d.debt_type == "credit_card"
                leftover = sum((f["amount"] for key, f in desired if key[0] == "debt_extra" and not card
                                and f.get("linked_debt") is not None and f["linked_debt"].id == i), D0)
                if not card:
                    own = max(pay - leftover, D0)     # a loan's own payment may be a linked recurring one
                parts[i] = {"minimum": float(own), "doubling": float(pay - own) if card else 0.0,
                            "extra": 0.0 if card else float(pay - own)}
        after = {i: max(b - paid.get(i, D0), D0) for i, b in balances.items()}
        for i, b in after.items():
            if b <= 0:
                finish.setdefault(i, month)
        history.append({i: float(b) for i, b in after.items()})
        if len(finish) == len(info):
            break
        # Not coming down over a year: it never finishes this way.
        if month > 12 and sum(history[-1].values()) >= sum(history[-13].values()):
            break
        # As schedule.roll_forward, but the avalanche's "all surplus" payment counts too.
        balances = {i: b + (b * rates[i]).quantize(D0) for i, b in after.items()}
        for i, b in balances.items():
            interest[i] += float(b - after[i])
    done = len(finish) == len(info)
    return {"months": month if done else None, "interest": sum(interest.values()), "finish": finish,
            "first_pay": first, "first_min": {i: p["minimum"] for i, p in parts.items()},
            "interest_by": interest, "history": history, "parts": parts,
            "unused": max(float(unused), 0.0)}


def compare(user, today, debt_ids=None):
    """Each way of paying the cards, run through the Planner month by month, side by
    side. Only looks: the user's own plan and payments aren't touched."""
    with reading_once():                     # all the plans share what they read
        return _compare(user, today, debt_ids)


def _compare(user, today, debt_ids):
    from .models import Debt
    from .outlook import _when
    from .usage_plan import get_strategy, leftover_debt, target_for, trying
    owed = set(Debt.objects.filter(user=user, is_active=True, current_balance__gt=0).values_list("id", flat=True))
    ids = owed & set(debt_ids or owed) or owed
    current = get_strategy(user)
    if not owed:
        return {"current": current, "plans": []}
    following = date(today.year + (today.month == 12), today.month % 12 + 1, 1)
    modes = ["avalanche", "double"]
    if current == "usage" or target_for(user, following) is not None:    # needs monthly targets to mean anything
        modes.insert(1, "usage")
    plans = []
    for mode in modes:
        with trying(mode):
            whole = planner_path(user, today)
        path = only(whole, ids)
        plans.append({"id": mode, "current": mode == current, **_when(path["months"], today),
                      "interest": round(path["interest"], 2) if path["months"] else None,
                      "payment": round(sum(path["first_pay"].values()), 2), "unused": round(whole["unused"], 2)})
    to = leftover_debt(user)
    return {"current": current, "plans": plans, "leftover_to": to.name if to else None}


def only(path, ids):
    """The path for some of the debts (the ones picked to look at)."""
    ids = set(ids)
    done = ids <= set(path["finish"])
    keep = lambda row: {i: v for i, v in row.items() if i in ids}
    finish = keep(path["finish"])
    months = max(finish.values(), default=0) if done else None
    return {"months": months, "interest": sum(keep(path["interest_by"]).values()), "finish": finish,
            "first_pay": keep(path["first_pay"]), "first_min": keep(path["first_min"]),
            "interest_by": keep(path["interest_by"]),
            "history": [keep(r) for r in path["history"][:months or None]], "parts": keep(path["parts"])}
