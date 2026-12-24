"""
A look ahead: when the debts finish, what it takes to finish them by a chosen
date, and what could help next. Figures come from the user's own data by fixed
rules, month by month; they're estimates, not financial advice.

  minimums - every debt pays only its minimum. A card's minimum follows its
             interest (interest plus the part that's left of today's minimum),
             so it shrinks with the balance; a loan's payment stays the same.
  pay      - a fixed amount a month: current pay (the Planner's, else the
             statements' average) less average spending. Minimums come first, what's
             left goes to the highest rate, and a finished debt's payment moves on.
  planner  - the same, with the Planner's bills (recurring payments and fund
             savings) in place of what statements show was spent. On double
             minimums: the Planner's own months instead (double_path.py).
  pace     - the same, with the amount the user enters (or the pay figure).
  goal     - the lowest fixed amount that finishes by the target date.
  whatif   - the Planner's amount (or the user's own) plus an extra amount a
             month, after an optional one-time payment to the highest rates.

The user can pick which debts to look at (only the cards, say). The other debts
keep being paid, so their payments come out of the money first.
"""
from calendar import monthrange
from datetime import date
from math import ceil

from django.utils import timezone

from .investments import add_months, summarize
from .models import Debt, EmergencyFund, Investment, RecurringItem

MAX_MONTHS = 600                      # 50 years: past this it's "not at this pace"
MIN_CARD_PRINCIPAL = 10.0             # a card's minimum always pays off at least this
PER_MONTH = {"weekly": 52 / 12, "biweekly": 26 / 12, "quarterly": 1 / 3, "halfyear": 1 / 6, "yearly": 1 / 12}
# Pay counts only what lands every month (2 bi-weekly, 4 weekly); the extra
# paycheques a couple of months a year are a bonus, not planned on.
PAY_PER_MONTH = {"weekly": 4, "biweekly": 2}
STALE_DAYS = 45
UTILIZATION_TARGETS = (50, 40, 30)    # % of the credit limit


def _debts(user):
    linked = {}
    for rec in RecurringItem.objects.filter(user=user, is_active=True, debt__isnull=False).exclude(category="income"):
        linked[rec.debt_id] = linked.get(rec.debt_id, 0.0) + float(rec.amount) * PER_MONTH.get(rec.frequency, 1)
    out = []
    for d in Debt.objects.filter(user=user, is_active=True, current_balance__gt=0).order_by("avalanche_order", "id"):
        balance, rate = float(d.current_balance), float(d.annual_interest_rate) / 100
        pays = linked.get(d.id, float(d.minimum_payment))
        # A card's minimum follows its interest (at least $10 off the balance). A 0%
        # debt has no interest to follow: its own minimum (even $0) is what it needs.
        follows_interest = d.debt_type == "credit_card" and d.id not in linked and rate > 0
        out.append({"id": d.id, "name": d.name, "balance": balance, "rate": rate, "pays": pays,
                    "rank": d.avalanche_order,                  # the user's own order, or highest rate first
                    "follows_interest": follows_interest, "is_card": d.debt_type == "credit_card",
                    "principal": max(pays - balance * rate / 12, MIN_CARD_PRINCIPAL),
                    "limit": float(d.credit_limit) if d.credit_limit else None})
    return out


def simulate(debts, budget=None, max_months=MAX_MONTHS, track=False):
    """Month by month. budget=None: minimums only. Returns months (None if never
    finished), total interest, each debt's finishing month and, with track=True,
    each debt's first payment, its interest and the balances after every month."""
    bal = {d["id"]: d["balance"] for d in debts}
    finish, interest_total = {}, 0.0
    first_pay, first_min, interest_by, history = {}, {}, {d["id"]: 0.0 for d in debts}, []
    # Extra money goes in the debts' order: highest rate first, or the user's own order.
    order = sorted(debts, key=lambda d: (d.get("rank", 0), -d["rate"]))
    if not debts:
        return {"months": 0, "interest": 0.0, "finish": finish, "first_pay": {}, "first_min": {},
                "interest_by": {}, "history": []}
    for month in range(1, max_months + 1):
        due = {}
        for d in debts:
            b = bal[d["id"]]
            if b <= 0:
                continue
            i = b * d["rate"] / 12
            interest_total += i
            interest_by[d["id"]] += i
            bal[d["id"]] = b + i
            due[d["id"]] = min(b + i, i + d["principal"] if d["follows_interest"] else d["pays"])
        before = dict(bal)
        left = budget
        for d in order:
            if d["id"] not in due:
                continue
            pay = due[d["id"]] if left is None else min(due[d["id"]], left)
            bal[d["id"]] -= pay
            if left is not None:
                left -= pay
        if left:
            for d in order:
                pay = min(bal[d["id"]], left)
                bal[d["id"]] -= pay
                left -= pay
                if left <= 0:
                    break
        if month == 1:
            first_pay = {k: before[k] - bal[k] for k in bal}
            first_min = dict(due)
        for d in debts:
            if bal[d["id"]] <= 0.005:
                bal[d["id"]] = 0.0
                finish.setdefault(d["id"], month)
        if track:
            history.append(dict(bal))
        if len(finish) == len(debts):
            break
    return {"months": month if len(finish) == len(debts) else None, "interest": interest_total, "finish": finish,
            "first_pay": first_pay, "first_min": first_min, "interest_by": interest_by, "history": history}


def budget_for(debts, months):
    """The lowest whole-dollar monthly amount that finishes within the months."""
    if not debts:
        return 0
    lo, hi = 0.0, sum(d["balance"] for d in debts) * 2 + 1
    for _ in range(40):
        mid = (lo + hi) / 2
        if simulate(debts, budget=mid, max_months=months)["months"]:
            hi = mid
        else:
            lo = mid
    return ceil(hi)


def _rows(pairs):
    return [{"label": label, "amount": round(amount, 2)} for label, amount in pairs if abs(amount) >= 0.005]


def last_full_month(user, today):
    """The latest month every account's statements fully cover ("YYYY-MM"), or None."""
    from expenses.models import Account, Statement
    ends = []
    for acc in Account.objects.filter(user=user, closed=False):
        st = Statement.objects.filter(account=acc).order_by("-period_end").first()
        if st and (today - st.period_end).days <= 90:
            ends.append(st.period_end)
    if not ends:
        return None
    y, m = min(ends).year, min(ends).month
    if min(ends).day < monthrange(y, m)[1]:
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)          # that month isn't complete yet
    return f"{y}-{m:02d}"


def _averages(user, today):
    """Average monthly income and everyday spending over the last 3 months every
    account's statements fully cover; else what the Planner has planned."""
    from assistant.advisor import _month_figures
    from expenses.models import Account, Statement

    ends = []
    for acc in Account.objects.filter(user=user, closed=False):
        st = Statement.objects.filter(account=acc).order_by("-period_end").first()
        if st and (today - st.period_end).days <= 90:
            ends.append(st.period_end)
    latest = max(ends) if ends else None
    months = []
    if ends:
        y, m = min(ends).year, min(ends).month
        if min(ends).day < monthrange(y, m)[1]:
            y, m = (y - 1, 12) if m == 1 else (y, m - 1)       # that month isn't complete yet
        while len(months) < 3:
            if not Statement.objects.filter(user=user, period_start__lte=date(y, m, monthrange(y, m)[1]),
                                            period_end__gte=date(y, m, 1)).exists():
                break
            months.append(f"{y}-{m:02d}")
            y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    names = [d.name.lower() for d in Debt.objects.filter(user=user)]
    names += [r.label.lower() for r in RecurringItem.objects.filter(user=user, debt__isnull=False)]

    income = living = moved = 0.0
    by_category = {}
    for ym in months:
        fig = _month_figures(user, ym)
        for name, value in fig["categories"].items():
            by_category[name] = by_category.get(name, 0.0) + float(value)
        paying_debts = sum(float(v) for k, v in fig["merchants"].items()
                           if any(n in str(fig["names"].get(k, k)).lower() for n in names))
        income += float(fig["income"])
        living += float(fig["spent"]) - paying_debts
        moved += float(fig["spent"]) - paying_debts - sum(float(v) for v in fig["categories"].values())
    if months and income > 0:
        rows = [(name, value / len(months)) for name, value in by_category.items()]
        rows.sort(key=lambda r: -r[1])
        if abs(moved) >= 0.5:
            rows.append(("Less debt payments and roommates' shares", moved / len(months)))
        return {"source": "statements", "months": months, "income": income / len(months),
                "living": max(living / len(months), 0.0), "latest_statement": latest, "spending": _rows(rows)}

    planned = RecurringItem.objects.filter(user=user, is_active=True, debt__isnull=True)
    income = sum(float(r.amount) * PAY_PER_MONTH.get(r.frequency, 1) for r in planned if r.category == "income")
    living = sum(float(r.amount) * PER_MONTH.get(r.frequency, 1) for r in planned if r.category != "income")
    rows = [(r.label, float(r.amount) * PER_MONTH.get(r.frequency, 1)) for r in planned if r.category != "income"]
    return {"source": "plan", "months": [], "income": income, "living": living, "latest_statement": latest,
            "spending": _rows(rows)}


def _when(months, today):
    return {"months": months, "date": add_months(today, months).isoformat() if months else None}


def _utilization(debts, history, today, targets=UTILIZATION_TARGETS):
    """How long until balances are under each share of the limits: all cards
    with a limit together, and each card alone. 0 months = already under."""
    cards = [d for d in debts if d["limit"]]
    if not cards:
        return None

    def reach(ids, target):
        limit = sum(d["limit"] for d in cards if d["id"] in ids)
        balance = sum(d["balance"] for d in cards if d["id"] in ids)
        # What has to come off today's balance to get there, before new interest.
        amount = {"amount": ceil(max(balance - limit * target / 100, 0))}
        if balance / limit * 100 < target:
            return {**_when(0, today), **amount}
        for month, row in enumerate(history, 1):
            if sum(row[i] for i in ids) / limit * 100 < target:
                return {**_when(month, today), **amount}
        return {**_when(None, today), **amount}

    every = {d["id"] for d in cards}
    return {"overall": {str(t): reach(every, t) for t in targets},
            "cards": {str(d["id"]): {str(t): reach({d["id"]}, t) for t in targets} for d in cards}}


def _scenario(result, debts, today, budget=None, targets=UTILIZATION_TARGETS):
    months = result["months"]
    paid = result["first_pay"]
    # What each debt needs this month: its minimum, or for a card, the interest plus
    # at least $10 off the balance (a card with no minimum set still needs paying).
    due = result.get("first_min") or {}
    parts = result.get("parts")                  # double minimums: doubling a card's payment isn't "extra"
    return {**_when(months, today),
            "interest": round(result["interest"], 2) if months else None,
            "budget": budget,
            "balances": [round(sum(row.values())) for row in result["history"]],
            "debts": {str(d["id"]): {
                "payment": round(paid.get(d["id"], 0), 2),
                # Only money above what the debt needs counts as extra, so the extra
                # goes where the plan says: the first debt in the payoff order.
                "minimum": round(pay_now if budget is None else min(due.get(d["id"], d["pays"]), pay_now), 2),
                "extra": round(parts[d["id"]]["extra"] if parts else
                               0 if budget is None else max(pay_now - due.get(d["id"], d["pays"]), 0), 2),
                "interest": round(result["interest_by"][d["id"]], 2) if months else None,
                **_when(result["finish"].get(d["id"]), today),
            } for d, pay_now in ((d, paid.get(d["id"], 0)) for d in debts)},
            "utilization": _utilization(debts, result["history"], today, targets)}


def _maturities(user, today):
    out = []
    for inv in Investment.objects.filter(user=user, is_active=True).prefetch_related("payments"):
        s = summarize(inv, today)
        when = s.get("maturity_date")
        if not when or s.get("matured"):
            continue
        d = date.fromisoformat(when)
        if (d - today).days <= 365:
            amount = s.get("maturity") or s.get("quoted_maturity") or s.get("projected_maturity")
            out.append({"name": inv.name, "date": when, "amount": amount, "currency": inv.currency})
    return sorted(out, key=lambda m: m["date"])


def _actions(user, debts, avg, pace_budget, pace, more, today):
    actions = []

    def add(level, title, text, **amounts):
        actions.append({"level": level, "title": title, "text": text,
                        "amounts": {k: round(v, 2) for k, v in amounts.items()}})

    latest = avg["latest_statement"]
    if latest is None or (today - latest).days > STALE_DAYS:
        add("warn", "Upload your latest statements",
            "Your newest statement is over 6 weeks old, so these figures may be out of date.")
    needed = sum(d["pays"] for d in debts)
    if debts and pace_budget < needed:
        add("warn", "Payments are more than what's left",
            "You have about {left} a month for debts, but the minimums need about {need}.",
            left=max(pace_budget, 0), need=needed)
    tight = [d for d in debts if d["limit"] and d["limit"] - d["balance"] <= d["limit"] * 0.05]
    if tight:
        d = min(tight, key=lambda t: t["limit"] - t["balance"])
        add("warn", f"{d['name']} is close to its limit",
            "It has {room} of room. Check what's due on it before your next pay, since going over can bring a fee.",
            room=max(d["limit"] - d["balance"], 0))
    if debts:
        top = max(d["rate"] for d in debts)
        same = [d["name"] for d in debts if top - d["rate"] < 0.0005]
        if len(debts) == 1:
            pass
        elif len(same) == len(debts):
            add("info", "Your debts cost about the same",
                "They all charge the same rate, so extra money saves the same interest on any of them.")
        elif len(same) == 1:
            add("info", f"Extra money saves the most on {same[0]}", f"It has your highest rate, {top * 100:.2f}%.")
        else:
            add("info", "Extra money saves the most on your highest-rate debts",
                f"{', '.join(same)} share the highest rate, {top * 100:.2f}%.")
    if pace["months"] and more["months"] and pace["months"] > more["months"]:
        add("info", "What an extra {extra} a month would do",
            f"You'd finish {pace['months'] - more['months']} months sooner and save about {{saved}} in interest.",
            extra=100, saved=max(pace["interest"] - more["interest"], 0))
    cards = [d for d in debts if d["follows_interest"]]
    if cards:
        d = min(cards, key=lambda c: c["principal"] / c["balance"])
        add("info", f"{d['name']}'s minimum barely moves the balance",
            "About {part} of its minimum pays down the balance each month; the rest is interest.",
            part=d["principal"])
    from .investments import emergency_fund
    fund = emergency_fund(user)[0]
    if fund and not fund.is_funded and fund.target_amount:
        add("info", "Your emergency fund isn't full yet", "It has {have} of its {goal} goal.",
            have=float(fund.current_balance), goal=float(fund.target_amount))
    return actions[:5]


def with_lump(debts, lump):
    """The debts after a one-time payment, highest rate first."""
    out = [dict(d) for d in debts]
    left = float(lump or 0)
    for d in sorted(out, key=lambda d: (d.get("rank", 0), -d["rate"])):
        pay = min(d["balance"], left)
        d["balance"] -= pay
        left -= pay
    return [d for d in out if d["balance"] > 0.005]


def build_outlook(user, target_months=36, budget=None, today=None, debt_ids=None, whatif_extra=0.0, whatif_lump=0.0,
                  usage_target=None):
    today = today or timezone.localdate()
    # Card usage targets: the usual three, plus one the user picked (e.g. 20%).
    targets = tuple(sorted(set(UTILIZATION_TARGETS) | ({int(usage_target)} if usage_target else set()), reverse=True))
    all_debts = _debts(user)
    debts = [d for d in all_debts if debt_ids is None or d["id"] in debt_ids] or all_debts
    other_payments = sum(d["pays"] for d in all_debts if d not in debts)

    def for_chosen(amount):
        return max(amount - other_payments, 0.0)

    avg = _averages(user, today)
    planned_pay = sum(float(r.amount) * PAY_PER_MONTH.get(r.frequency, 1) for r in
                      RecurringItem.objects.filter(user=user, is_active=True, category="income"))
    pay = planned_pay or avg["income"]
    estimated = pay - avg["living"]
    pay_budget = max(estimated, 0.0)
    pace_budget = for_chosen(budget if budget is not None else pay_budget)
    pay_budget = for_chosen(pay_budget)
    active = RecurringItem.objects.filter(user=user, is_active=True)
    pay_rows = [(r.label, float(r.amount) * PAY_PER_MONTH.get(r.frequency, 1)) for r in active.filter(category="income")]
    # Payments linked to a debt with a balance are that debt's payment (counted
    # with the debts); one linked to a debt that's paid off is just a bill now.
    owing = {d["id"] for d in all_debts}
    bill_rows = [(r.label, float(r.amount) * PER_MONTH.get(r.frequency, 1))
                 for r in active.exclude(category="income") if r.debt_id is None or r.debt_id not in owing]
    bills = sum(amount for _, amount in bill_rows)
    from .investments import emergency_fund
    fund, linked = emergency_fund(user, today)
    # Linked RDs' deposits are already among the bills.
    savings = float(fund.monthly_contribution) if fund and not fund.is_funded and not linked else 0.0
    planner_pay = planned_pay
    planner_budget = for_chosen(planner_pay - bills - savings)

    minimum = simulate(debts, track=True)
    on_pay = simulate(debts, budget=pay_budget, track=True)
    on_planner = simulate(debts, budget=planner_budget, track=True)
    double = _double(user, debts, today)
    if double:                                   # what the Planner really asks for, not highest rate first
        on_planner = double["path"]
        planner_budget = sum(on_planner["first_pay"].values())
    pace = simulate(debts, budget=pace_budget, track=True)
    more = simulate(debts, budget=pace_budget + 100)
    # Never below the minimums, even when a far-off date would allow less.
    goal_budget = max(budget_for(debts, target_months), ceil(sum(d["pays"] for d in debts)))
    goal = simulate(debts, budget=goal_budget, max_months=target_months, track=True)
    income_needed = goal_budget + other_payments + avg["living"]
    planner_needed = goal_budget + other_payments + bills + savings
    chosen_minimums = sum(d["pays"] for d in debts)
    latest_pay = "planner" if planned_pay else "statements"

    # What if: the plan the user is looking at, with more a month and/or a lump sum.
    whatif = None
    if whatif_extra or whatif_lump:
        base_key, base_budget = ("pace", pace_budget) if budget is not None else ("planner", planner_budget)
        lumped = with_lump(debts, whatif_lump)
        if double and base_key == "planner":
            from .double_path import only, planner_path
            lumped = debts
            run = only(planner_path(user, today, whatif_extra, whatif_lump), {d["id"] for d in debts})
        else:
            run = simulate(lumped, budget=base_budget + whatif_extra, track=True)
        whatif = {"base": base_key, "extra": round(whatif_extra, 2), "lump": round(whatif_lump, 2),
                  **_scenario(run, lumped, today, round(base_budget + whatif_extra, 2), targets=targets)}

    return {
        "as_of": today.isoformat(),
        "has_debts": bool(debts),
        "basis": {"source": avg["source"], "months": avg["months"], "income": round(avg["income"], 2),
                  "pay": round(pay, 2), "pay_source": latest_pay,
                  "planner_pay": round(planner_pay, 2), "planner_bills": round(bills, 2),
                  "planner_savings": round(savings, 2),
                  "breakdown": {
                      "pay": _rows(pay_rows) or _rows([("Average deposits on your statements", avg["income"])]),
                      "bills": _rows(sorted(bill_rows, key=lambda r: -r[1])),
                      "spending": avg["spending"],
                      "minimums": _rows([(d["name"], d["pays"]) for d in all_debts]),
                  },
                  "living": round(avg["living"], 2), "estimated_budget": round(estimated, 2),
                  "budget": round(pace_budget, 2), "entered": budget is not None},
        "total_debt": round(sum(d["balance"] for d in debts), 2),
        "monthly_interest": round(sum(d["balance"] * d["rate"] / 12 for d in debts), 2),
        "debts_need": round(sum(d["pays"] for d in all_debts), 2),
        "chosen_need": round(chosen_minimums, 2),
        "other_payments": round(other_payments, 2),
        "all_debts": [{"id": d["id"], "name": d["name"], "balance": round(d["balance"], 2), "pays": round(d["pays"], 2),
                       "is_card": d["is_card"], "chosen": d in debts} for d in all_debts],
        "utilization_targets": list(targets),
        "scenarios": {"minimums": _scenario(minimum, debts, today, targets=targets),
                      "pay": _scenario(on_pay, debts, today, round(pay_budget, 2), targets=targets),
                      "planner": _scenario(on_planner, debts, today, round(planner_budget, 2), targets=targets),
                      "pace": _scenario(pace, debts, today, round(pace_budget, 2), targets=targets),
                      "goal": _scenario(goal, debts, today, goal_budget, targets=targets)},
        "whatif": whatif,
        # On double minimums: how next month's payment on each debt is made up, and where the leftover goes.
        "double": double["info"] if double else None,
        "goal": {"target_months": target_months, "target_date": add_months(today, target_months).isoformat(),
                 "budget": goal_budget, "income_needed": round(income_needed, 2),
                 "income_gap": round(income_needed - pay, 2),
                 "minimums": round(chosen_minimums, 2), "extra": round(goal_budget - chosen_minimums, 2),
                 "other_payments": round(other_payments, 2),
                 "planner_income_needed": round(planner_needed, 2),
                 "planner_income_gap": round(planner_needed - planner_pay, 2)},
        "debts": [{"id": d["id"], "name": d["name"], "balance": round(d["balance"], 2),
                   "rate": round(d["rate"] * 100, 2),
                   "is_card": d["is_card"], "limit": round(d["limit"], 2) if d["limit"] else None,
                   "room": round(d["limit"] - d["balance"], 2) if d["limit"] else None,
                   "utilization": round(d["balance"] / d["limit"] * 100, 1) if d["limit"] else None}
                  for d in debts],
        "maturities": _maturities(user, today),
        "actions": _actions(user, debts, avg, pace_budget, pace, more, today),
        # On the card usage plan: when the cards get under each target by the Planner's own
        # card plan (the same months as the Debt plan screen and Aurora), not the estimate above.
        "planner_utilization": _planner_utilization(user, all_debts, today, targets),
    }


def _double(user, debts, today):
    """The Planner's own months when it pays double minimums; None otherwise."""
    from .usage_plan import double_base, get_strategy, leftover_debt
    if not debts or get_strategy(user) != "double":
        return None
    from .double_path import only, planner_path
    path = only(planner_path(user, today), {d["id"] for d in debts})
    to = leftover_debt(user)
    return {"path": path, "info": {
        "base": float(double_base(user)), "leftover_to": to.name if to else None,
        "parts": {str(i): {k: round(v, 2) for k, v in p.items()} for i, p in path["parts"].items()}}}


def _planner_utilization(user, debts, today, targets):
    """Like _utilization, but month by month from the card usage plan (usage_plan.card_status
    months: each card's balance after that month's payments). None unless the Planner pays
    the cards by the usage plan."""
    from .usage_plan import card_status, get_strategy
    if get_strategy(user) != "usage":
        return None
    cards = [d for d in debts if d["is_card"] and d["limit"]]
    months = card_status(user, today).get("months") or []
    if not cards or not months:
        return None

    def reach(group, target):
        limit = sum(d["limit"] for d in group)
        now = sum(d["balance"] for d in group)
        amount = {"amount": ceil(max(now - limit * target / 100, 0))}
        if now / limit * 100 < target:
            return {**_when(0, today), **amount}
        for i, row in enumerate(months):
            owed = sum(float(row.get("cards", {}).get(d["name"], d["balance"])) for d in group)
            if owed / limit * 100 < target:
                return {**_when(i, today), **amount}
        return {**_when(None, today), **amount}

    return {"overall": {str(t): reach(cards, t) for t in targets},
            "cards": {str(d["id"]): {str(t): reach([d], t) for t in targets} for d in cards},
            "through": months[-1]["month"]}
