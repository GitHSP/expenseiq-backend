"""
Card usage plan: a target for each month ("December 90%, January 85%,
February 80%"), and where the credit cards stand against it today: each
card's balance, limit and usage, all cards together, and how much has to
come off the cards to be under this month's target.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date
from decimal import ROUND_DOWN, ROUND_UP, Decimal

from django.conf import settings
from django.db import models

from .once import fact, looking_ahead, once, reading_facts


class UsageTarget(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="usage_targets")
    month = models.DateField()                     # the 1st of the month
    target = models.PositiveSmallIntegerField()    # % of all card limits

    class Meta:
        unique_together = ["user", "month"]
        ordering = ["month"]


class CardStrategy(models.Model):
    """How the Planner pays the cards beyond their minimums: avalanche (all
    the surplus to the highest-rate card) or the usage targets (enough on
    each card to get under this month's target)."""
    MODES = [("avalanche", "Avalanche"), ("usage", "Usage target"), ("double", "Double minimums")]
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="card_strategy")
    mode = models.CharField(max_length=10, choices=MODES, default="avalanche")
    # Double minimums: every card pays twice its bank minimum, and what's left over goes
    # to this one debt (e.g. the education loan). Other debts keep their own payments.
    leftover_debt = models.ForeignKey("financial_planner.Debt", null=True, blank=True, on_delete=models.SET_NULL,
                                      related_name="+")
    # Double minimums never pay a card less than this (or what it owes, if less). 0 = no base.
    double_base = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal("100.00"))
    # The usage plan as a rule: start% in rule_from's month, step% lower each month after,
    # never below floor% (0: until the cards are paid off). Every month works itself out;
    # a month saved by hand (UsageTarget) overrides it.
    rule_start = models.PositiveSmallIntegerField(null=True, blank=True)
    rule_step = models.PositiveSmallIntegerField(null=True, blank=True)
    rule_floor = models.PositiveSmallIntegerField(null=True, blank=True)
    rule_from = models.DateField(null=True, blank=True)


def get_rule(user):
    """The user's usage rule (start, step, floor, from), or None."""
    cs = once(("rule", user.pk), lambda: CardStrategy.objects.filter(user=user).first())
    return cs if cs and cs.rule_start and cs.rule_from else None


def rule_value(rule, first):
    """The rule's target for the month starting `first` (None before the rule starts)."""
    i = (first.year - rule.rule_from.year) * 12 + first.month - rule.rule_from.month
    if i < 0:
        return None
    return max(rule.rule_start - rule.rule_step * i, rule.rule_floor or 0)


def target_for(user, first):
    """That month's usage target: one set by hand for the month, else the rule's, else None."""
    if looking_ahead():
        row = once(("targets", user.pk), lambda: dict(
            UsageTarget.objects.filter(user=user).values_list("month", "target"))).get(first)
    else:
        row = UsageTarget.objects.filter(user=user, month=first).values_list("target", flat=True).first()
    if row is not None:
        return row
    rule = get_rule(user)
    return rule_value(rule, first) if rule else None


def plan_targets(user, today):
    """The plan from this month on: [(month, target, by_hand)]. With a rule, it runs
    until the rule reaches its floor (and through any later month set by hand)."""
    from types import SimpleNamespace
    first = month_start(today)
    rows = {t.month: t.target for t in UsageTarget.objects.filter(user=user, month__gte=first)}
    rule = get_rule(user)
    if not rule:
        return [SimpleNamespace(month=m, target=t, by_hand=True) for m, t in sorted(rows.items())]
    out, m = [], first
    last = max(rows, default=first)
    for _ in range(72):
        v = rule_value(rule, m)
        out.append(SimpleNamespace(month=m, target=rows.get(m, v), by_hand=m in rows))
        if m >= last and (v is None or v <= (rule.rule_floor or 0)):
            break
        m = _add_months(m, 1)
    return [t for t in out if t.target is not None]


def set_rule(user, start, step, floor=30, today=None):
    """Save the usage plan as a rule from this month: start%, step% lower a month,
    never below floor%, and pay the cards by it (the usage plan). Replaces the months saved from this month on (the old list),
    so nothing stale is left behind. Returns the rule."""
    from django.utils import timezone
    try:
        start, step, floor = (int(round(float(v))) for v in (start, step, floor if floor not in (None, "") else 0))
    except (TypeError, ValueError):
        raise ValueError("Give a starting %, how much lower each month, and where to stop.")
    if not 1 <= start <= 100 or not 1 <= step <= 50 or not 0 <= floor <= start:
        raise ValueError("Start between 1 and 100%, lower by 1 to 50% a month, and stop between 0% and the start.")
    first = month_start(today or timezone.localdate())
    # Saving a rule means paying by it: the Planner switches to the usage plan.
    CardStrategy.objects.update_or_create(user=user, defaults={
        "mode": "usage", "rule_start": start, "rule_step": step, "rule_floor": floor, "rule_from": first})
    UsageTarget.objects.filter(user=user, month__gte=first).delete()
    return {"start": start, "step": step, "floor": floor, "from": first.strftime("%Y-%m")}


def clear_rule(user):
    CardStrategy.objects.filter(user=user).update(rule_start=None, rule_step=None, rule_floor=None, rule_from=None)


_trying = ContextVar("card_strategy_being_tried", default=None)


@contextmanager
def trying(mode):
    """Read the Planner as if `mode` were picked, for this request only: nothing is
    saved. Only for reading months ahead (double_path.compare)."""
    token = _trying.set(mode)
    try:
        yield
    finally:
        _trying.reset(token)


def get_strategy(user):
    if _trying.get():
        return _trying.get()
    return once(("strategy", user.pk), lambda: CardStrategy.objects.filter(user=user)
                .values_list("mode", flat=True).first()) or "avalanche"


def double_base(user):
    """The least a card pays on double minimums (CAD)."""
    v = once(("double base", user.pk), lambda: CardStrategy.objects.filter(user=user).values_list("double_base", flat=True).first())
    return Decimal("100.00") if v is None else v


def leftover_choices(user):
    """The debts that can take the leftover on double minimums: every active debt
    that isn't a card, highest rate first."""
    from .models import Debt
    return list(Debt.objects.filter(user=user, is_active=True, current_balance__gt=0)
                .exclude(debt_type="credit_card").order_by("-annual_interest_rate", "avalanche_order", "id"))


def leftover_debt(user):
    """Where the leftover goes on double minimums: the debt the user picked, else the
    highest-rate debt that isn't a card (with interest). None if there's none."""
    return once(("leftover to", user.pk), lambda: _leftover_debt(user))


def _leftover_debt(user):
    cs = CardStrategy.objects.filter(user=user).select_related("leftover_debt").first()
    picked = cs.leftover_debt if cs else None
    if picked and picked.is_active and picked.current_balance > 0:
        return picked
    return next((d for d in leftover_choices(user) if d.annual_interest_rate > 0), None)


DEFAULT_START, DEFAULT_STEP, DEFAULT_MONTHS = 90, 5, 12


def set_strategy(user, mode, today=None, leftover=None, base=None):
    """Picking the usage plan with no targets from this month on fills them in:
    90% this month, 5% lower each month until the cards are paid off, so the
    Planner always has a target to follow. Returns the targets filled in, or None."""
    from django.utils import timezone
    if mode not in dict(CardStrategy.MODES):
        raise ValueError("Pay cards by 'avalanche', 'usage' or 'double'.")
    defaults = {"mode": mode}
    if leftover is not None:
        from .models import Debt
        debt = Debt.objects.filter(user=user, pk=leftover, is_active=True).exclude(debt_type="credit_card").first()
        if debt is None:
            raise ValueError("The leftover goes to one of your debts that isn't a card.")
        defaults["leftover_debt"] = debt
    if base is not None:
        try:
            base = Decimal(str(base)).quantize(Decimal("0.01"))
        except ArithmeticError:
            raise ValueError("The least per card must be an amount like 100.")
        if not base.is_finite() or not 0 <= base <= 5000:
            raise ValueError("The least per card must be between 0 and 5,000.")
        defaults["double_base"] = base
    CardStrategy.objects.update_or_create(user=user, defaults=defaults)
    first = month_start(today or timezone.localdate())
    if mode == "usage" and not get_rule(user) and not UsageTarget.objects.filter(user=user, month__gte=first).exists():
        filled = step_down(user, DEFAULT_START, DEFAULT_STEP, DEFAULT_MONTHS, today)
        return {**filled, **continue_plan(user, today)}
    continue_plan(user, today)
    return None


STEP_FLOOR = 30          # below 30% usage is where card usage stops hurting


def step_down(user, start, step, months=6, today=None):
    """Targets that come down `step`% a month from `start`% this month
    (90, 85, 80...), never below 30%. Saves and returns them."""
    from django.utils import timezone
    try:
        start, step, months = int(round(float(start))), int(round(float(step))), int(months)
    except (TypeError, ValueError):
        raise ValueError("Give a starting % and how much lower each month.")
    if not 1 <= start <= 100 or not 1 <= step <= 50 or not 1 <= months <= 24:
        raise ValueError("Start between 1 and 100%, lower by 1 to 50% a month, for up to 24 months.")
    first = month_start(today or timezone.localdate())
    targets = {_add_months(first, i).strftime("%Y-%m"): max(start - step * i, min(start, STEP_FLOOR))
               for i in range(months)}
    return set_targets(user, targets)


def continue_plan(user, today=None):
    """The usage plan keeps going until the cards are paid off: after its last
    month, the target keeps coming down by the plan's own monthly step (the
    last two months' difference, else 5%) down to 0%. Only in usage mode, and
    only adds months. Returns the months added."""
    from django.utils import timezone
    if get_strategy(user) != "usage" or get_rule(user):
        return {}                                      # a rule already runs on by itself
    first = month_start(today or timezone.localdate())
    plan = list(UsageTarget.objects.filter(user=user, month__gte=first).order_by("month"))
    if not plan or plan[-1].target == 0:
        return {}
    step = plan[-2].target - plan[-1].target if len(plan) > 1 else 0
    step = step if step > 0 else DEFAULT_STEP
    month, value, added = plan[-1].month, plan[-1].target, {}
    while value > 0 and len(added) < 60:
        month, value = _add_months(month, 1), max(value - step, 0)
        UsageTarget.objects.update_or_create(user=user, month=month, defaults={"target": value})
        added[month.strftime("%Y-%m")] = value
    return added


def usage_extras(user, year, month, planned, balances=None):
    """In usage mode: what to pay each card on top of what's already planned
    for it (`planned`: {debt_id: amount}) to be under that month's target.
    {debt_id: (extra, target)}, or None when there's no target that month."""
    from django.utils import timezone
    from .models import Debt
    first = date(year, month, 1)
    target = target_for(user, first)
    if target is None:
        return None
    cards = once(("cards", user.pk), lambda: list(Debt.objects.filter(user=user, debt_type="credit_card", is_active=True)))
    if balances is not None:
        for c in cards:
            c.current_balance = balances.get(c.id, c.current_balance)      # in memory only
    # Usage is every open card's balance over every open card's limit: a card at
    # $0 still counts toward the limit.
    limit = sum((c.credit_limit for c in cards if c.credit_limit), Decimal("0"))
    cards = [c for c in cards if c.current_balance > 0]
    if not limit:
        return None
    balance = sum((c.current_balance for c in cards if c.credit_limit), Decimal("0"))
    need = max(balance - limit * target / 100, Decimal("0")).quantize(Decimal("1"), rounding=ROUND_UP)
    out = {}
    for row in split_payments(cards, need, timezone.localdate(), interest_in_balance=balances is not None):
        extra = (Decimal(row["pay"]) - planned.get(row["debt_id"], Decimal("0"))).quantize(Decimal("1"), rounding=ROUND_UP)
        if extra > 0:
            out[row["debt_id"]] = (extra, target)
    return out


def month_start(d):
    return date(d.year, d.month, 1)


def set_targets(user, targets):
    """targets: {"2026-12": 90, ...}; a target of 0 or None removes that month."""
    saved = {}
    for key, value in targets.items():
        try:
            year, month = (int(x) for x in str(key)[:7].split("-"))
            first = date(year, month, 1)
        except (TypeError, ValueError):
            raise ValueError(f"'{key}' isn't a month like 2026-12.")
        if value in (None, 0, "0", ""):
            UsageTarget.objects.filter(user=user, month=first).delete()
            continue
        try:
            pct = int(round(float(value)))
        except (TypeError, ValueError):
            raise ValueError(f"'{value}' isn't a percentage.")
        if not 1 <= pct <= 100:
            raise ValueError("A usage target is between 1 and 100%.")
        UsageTarget.objects.update_or_create(user=user, month=first, defaults={"target": pct})
        saved[first.strftime("%Y-%m")] = pct
    return saved


@reading_facts()
def card_status(user, today):
    from .models import Debt
    cards = list(Debt.objects.filter(user=user, debt_type="credit_card", is_active=True).order_by("name"))
    rows, balance, limit = [], Decimal("0"), Decimal("0")
    for c in cards:
        row = {"name": c.name, "balance": str(c.current_balance), "limit": str(c.credit_limit) if c.credit_limit else None,
               "usage_percent": float(c.utilization_percent) if c.utilization_percent is not None else None,
               "minimum_payment": str(c.minimum_payment), "due_day": c.due_day}
        rows.append(row)
        if c.credit_limit:
            balance += c.current_balance
            limit += c.credit_limit
    usage = float(round(balance / limit * 100, 1)) if limit else None
    plan = plan_targets(user, today)
    current = next((t for t in plan if t.month == month_start(today)), None)
    rule = get_rule(user)
    out = {"cards": rows, "total_balance": str(balance), "total_limit": str(limit) if limit else None,
           "usage_percent": usage,
           "plan": [{"month": t.month.strftime("%Y-%m"), "target": t.target, **({"by_hand": t.by_hand} if rule else {})}
                    for t in plan],
           "rule": {"start": rule.rule_start, "step": rule.rule_step, "floor": rule.rule_floor,
                    "from": rule.rule_from.strftime("%Y-%m")} if rule else None,
           "this_month_target": current.target if current else None,
           "strategy": get_strategy(user),
           "double_base": str(double_base(user)),
           "leftover_debt": _brief(leftover_debt(user)),
           "leftover_choices": [_brief(d) for d in leftover_choices(user)]}
    if current and limit:
        allowed = (limit * current.target / 100).quantize(Decimal("0.01"))
        need = max(balance - allowed, Decimal("0")).quantize(Decimal("1"), rounding=ROUND_UP)
        out["to_pay_off_this_month"] = str(need)
        out["on_track"] = need == 0
        out["payments"] = split_payments(cards, need, today)
        # The Planner's own card payments this month (what's ticked and what's left), so this
        # screen matches the checklist instead of working the month out again from balances
        # the ticked payments have already lowered.
        planner = planner_card_payments(user, today, cards)
        if planner:
            from .services import still_to_come_off
            pending = still_to_come_off(user, today)
            after = sum((max(c.current_balance - sum((a for _, a, _ in pending.get(c.id, [])), Decimal("0")), Decimal("0"))
                         for c in cards if c.credit_limit), Decimal("0"))
            out["planner_payments"] = planner
            out["usage_after_planner"] = float(round(after / limit * 100, 1))
            out["on_track_with_planner"] = after <= allowed
    if limit:
        # On the usage plan and double minimums the months are the Planner's own payments;
        # otherwise (highest rate first) it shows what the targets would take. Double
        # minimums doesn't pay by the targets, so it stops where the Planner's months stop.
        out["months"] = month_by_month([c for c in cards if c.credit_limit], plan, today,
                                       user if out["strategy"] in ("usage", "double") else None,
                                       to_target=out["strategy"] != "double")
        out["this_month_end"] = this_month_end(user, today, cards, limit, current.target if current else None)
        from .card_forecast import card_forecast
        from .services import preview_next_month
        nxt = preview_next_month(user, today)
        out["next_month"] = next_month_cards(user, today, cards, nxt)
        out["with_usual_spending"] = card_forecast(user, today, nxt)
    return out


def this_month_end(user, today, cards, limit, target):
    """Where the cards end this month by the Planner: today's balances less only the
    payments still to come off them (nothing left to pay: they stay where they are),
    next to this month's target and to last month's statements."""
    from calendar import monthrange
    from expenses.models import Statement
    from .models import Debt
    from .services import still_to_come_off
    cards = [c for c in cards if c.credit_limit]
    pending = still_to_come_off(user, today)
    now = sum((c.current_balance for c in cards), Decimal("0.00"))
    end = sum((max(c.current_balance - sum((a for _, a, _ in pending.get(c.id, [])), Decimal("0")), Decimal("0"))
               for c in cards), Decimal("0.00"))
    # Every card, so one paid off this month still counts in what was paid.
    planned = planner_card_payments(user, today, list(Debt.objects.filter(user=user, debt_type="credit_card")))
    out = {"balance_now": str(now), "paid_this_month": str(sum((Decimal(p["paid"]) for p in planned), Decimal("0.00"))),
           "still_to_pay": str(sum((Decimal(p["left"]) for p in planned), Decimal("0.00"))),
           "still_to_come_off": str(now - end), "balance_at_month_end": str(end),
           "usage_at_month_end": float(round(end / limit * 100, 1)), "target": target}
    if target:
        gap = max(end - limit * target / 100, Decimal("0")).quantize(Decimal("1"), rounding=ROUND_UP)
        out["short_of_target_by"] = str(gap)               # not planned: only if the user pays it
    # Last month: every card's statement that ended in it (a card without one: no comparison).
    prev = _add_months(month_start(today), -1)
    last = Decimal("0.00")
    for c in cards:
        st = (Statement.objects.filter(account__debt_id=c.id, new_balance__isnull=False, period_end__gte=prev,
                                       period_end__lte=date(prev.year, prev.month, monthrange(prev.year, prev.month)[1]))
              .order_by("-period_end").first())
        if st is None:
            last = None
            break
        last += st.new_balance
    # What this month's card statements put on: why the cards can be over the target with
    # everything paid. A statement covers about a month, so part can be from last month.
    added = []
    for st in Statement.objects.filter(account__debt_id__in=[c.id for c in cards], period_end__gte=month_start(today),
                                       period_end__lte=today).select_related("account__debt").order_by("period_end"):
        charges = -sum((t.amount for t in st.transactions.all() if t.amount < 0), Decimal("0.00"))
        interest = last_interest(st) or Decimal("0.00")
        added.append({"name": st.account.debt.name, "statement_to": st.period_end.isoformat(),
                      "interest": str(interest), "spending_and_fees": str(charges - interest)})
    out["added_on_statements"] = added
    out["last_month_statements"] = str(last) if last is not None and cards else None
    out["change_from_last_month"] = str(end - last) if last is not None and cards else None
    return out


def planner_card_payments(user, today, cards):
    """This month's Planner checklist payments on each card: what's planned, paid and
    left. [{debt_id, name, due_day, planned, paid, left, items: [{label, amount, paid}]}],
    biggest first; [] when this month's Planner has no card payments."""
    from .models import ChecklistItem
    by_id = {c.id: c for c in cards}
    rows = {}
    for it in (ChecklistItem.objects.filter(monthly_plan__user=user, monthly_plan__year=today.year,
                                            monthly_plan__month=today.month, category__in=("debt_min", "debt_extra"),
                                            linked_debt_id__in=list(by_id)).order_by("id")):
        amount = (it.paid_amount if it.is_completed and it.paid_amount else it.amount) or Decimal("0")
        if amount <= 0:
            continue
        c = by_id[it.linked_debt_id]
        r = rows.setdefault(c.id, {"debt_id": c.id, "name": c.name, "due_day": c.due_day, "planned": Decimal("0.00"),
                                   "paid": Decimal("0.00"), "items": []})
        r["planned"] += amount
        if it.is_completed:
            r["paid"] += amount
        r["items"].append({"label": it.label, "amount": str(amount), "paid": it.is_completed})
    out = []
    for r in sorted(rows.values(), key=lambda r: -r["planned"]):
        out.append({**r, "planned": str(r["planned"]), "paid": str(r["paid"]), "left": str(r["planned"] - r["paid"])})
    return out


def next_month_cards(user, today, cards, nxt=None):
    """How the Planner gets to next month's card usage, card by card: the balance now,
    this month's payments still to come off it (not ticked, or ticked but not in the
    balance yet), a month's interest, the start of next month, and next month's
    planned payments. The same numbers as the Planner's next-month preview."""
    from .services import preview_next_month, projected_balances, still_to_come_off
    pending = still_to_come_off(user, today)
    start = projected_balances(user, today)
    nxt = nxt or preview_next_month(user, today)
    planned = nxt.get("per_debt", {})
    rows = []
    for c in cards:
        if not c.credit_limit:
            continue
        left = pending.get(c.id, [])
        owed = c.current_balance - sum((a for _, a, _ in left), Decimal("0.00"))
        begin = start.get(c.id, c.current_balance)
        after = max(begin - planned.get(c.id, Decimal("0.00")), Decimal("0.00"))
        under = (c.credit_limit * MAXED_OUT / 100).quantize(Decimal("1"), rounding=ROUND_DOWN) - 1
        rows.append({"name": c.name, "balance_now": str(c.current_balance),
                     "still_to_pay_this_month": [{"label": l, "amount": str(a), "ticked": t} for l, a, t in left],
                     "interest": str((begin - max(owed, Decimal("0.00"))).quantize(Decimal("0.01"))),
                     "start_of_next_month": str(begin),
                     "planned_next_month": str(planned.get(c.id, Decimal("0.00"))),
                     "after_planned_payments": str(after.quantize(Decimal("0.01"))),
                     "usage_after_planned": float(round(after / c.credit_limit * 100, 1)),
                     # Paying this much more (from anywhere) gets it just under 90% of the limit.
                     "extra_to_get_under_90": str(max(after - under, Decimal("0")).quantize(Decimal("1"), rounding=ROUND_UP))})
    pays = [{"label": r["label"], "amount": str(r["amount"]), "due_day": r["due_day"]}
            for r in nxt["payments"] if r["category"] in ("debt_min", "debt_extra")]
    return {"month": f"{nxt['year']}-{nxt['month']:02d}", "cards": rows, "payments": pays,
            "usage": nxt["card_usage"],
            "extra_to_get_all_under_90": str(sum((Decimal(r["extra_to_get_under_90"]) for r in rows), Decimal("0"))),
            "note": ("extra_to_get_under_90: paid on top of the Planner's payment next month (from savings, a gift, "
                     "anywhere), it gets that card just under 90% of its limit (next month's own interest not "
                     "included, so round up a little). When it's paid, record it with add_extra_payment: the "
                     "balance drops and the bank's cash flow isn't changed. "
                     "Next month starts from today's balances less this month's card payments still to come off "
                     "(if one was already paid and the balance already shows it, tick it with "
                     "balance_already_updated so it isn't taken off twice), plus a month's interest.")}


def _add_months(d, n):
    y, m = divmod(d.month - 1 + n, 12)
    return date(d.year + y, m + 1, 1)


def month_by_month(cards, plan, today, user=None, to_target=True):
    """Each planned month, with interest: what comes off the cards that month and
    where usage ends. The first 12 months are the Planner's own plan (the same
    payments as the checklist and Cash flow: minimums, $50 below the statement,
    the usage target; this month, what's still to come off). Later months go on
    from there paying what the target needs, highest rate first, with a month's
    interest each (to_target=False: they're left out). An estimate: new spending isn't counted."""
    if not plan:
        return []
    targets = {t.month: t.target for t in plan}
    limit = sum((c.credit_limit for c in cards), Decimal("0"))
    bal = {c.id: c.current_balance for c in cards}
    rows, first, last = [], month_start(today), max(targets)
    m = first
    if user is not None:
        from .schedule import card_months
        planned = card_months(user, cards, today, last)
        prev_after = None
        for when, mo in planned.items():
            start, paid, after = (sum(mo[k].values(), Decimal("0")) for k in ("start", "paid", "after"))
            interest = max(start - prev_after, Decimal("0")) if prev_after is not None else Decimal("0")
            rows.append({"month": when.strftime("%Y-%m"), "target": targets.get(when), "interest_added": str(interest.quantize(Decimal("0.01"))),
                         "pay_off": str(paid.quantize(Decimal("1"), rounding=ROUND_UP)), "owed_after": str(after.quantize(Decimal("0.01"))),
                         "usage_after": float(round(after / limit * 100, 1)) if limit else None, "planner": True,
                         "cards": _per_card(cards, mo["after"]), "pays": _per_card(cards, mo["paid"])})
            prev_after = after
            bal = dict(mo["after"])
            m = _add_months(when, 1)
    while to_target and m <= last:
        interest = Decimal("0")
        if m != first:
            for c in cards:
                i = (bal[c.id] * c.annual_interest_rate / 1200).quantize(Decimal("0.01"))
                bal[c.id] += i
                interest += i
        owed = sum(bal.values(), Decimal("0"))
        target = targets.get(m)
        pay = Decimal("0")
        pays = {}
        if target:
            pay = max(owed - limit * target / 100, Decimal("0")).quantize(Decimal("1"), rounding=ROUND_UP)
            left = pay
            for c in sorted(cards, key=lambda c: -c.annual_interest_rate):
                p = min(left, bal[c.id])
                bal[c.id] -= p
                pays[c.id] = p
                left -= p
        after = sum(bal.values(), Decimal("0"))
        rows.append({"month": m.strftime("%Y-%m"), "target": target, "interest_added": str(interest),
                     "pay_off": str(pay), "owed_after": str(after.quantize(Decimal("0.01"))),
                     "usage_after": float(round(after / limit * 100, 1)) if limit else None,
                     "cards": _per_card(cards, bal), "pays": _per_card(cards, pays)})
        m = _add_months(m, 1)
    return rows


def _per_card(cards, balances):
    """{card name: balance after that month's payments} for the month-by-month rows."""
    return {c.name: str(Decimal(balances.get(c.id, Decimal("0"))).quantize(Decimal("0.01"))) for c in cards}


BELOW_STATEMENT = Decimal("50")


def last_interest(statement):
    """The interest the card's statement actually charged, or None."""
    from expenses.income_policy import is_charge
    total = Decimal("0")
    for t in statement.transactions.filter(amount__lt=0):
        text = f"{t.title} {t.description}".lower()
        if "interest" in text and "reversal" not in text and is_charge(text):
            total -= t.amount
    return total if total > 0 else None


def statement_floor(debt, today=None, interest_in_balance=False):
    """Every card has to come down to at least $50 below its last statement on
    the next bill, interest included. What to pay for that, or None (no
    statement, or already that low).
    The Planner balance is the card's real balance now; the next bill adds
    interest on top, estimated from what the last statement charged (or the
    rate when it shows none). interest_in_balance: a projected balance that
    already has the month's interest in it (next month's preview)."""
    from expenses.models import Statement

    def read():
        st = (Statement.objects.filter(account__debt=debt, new_balance__isnull=False)
              .order_by("-period_end", "-id").first())
        return st, last_interest(st) if st else None
    st, charged = fact(("last statement", debt.pk), read)
    if not st:
        return None
    rate_interest = (debt.current_balance * debt.annual_interest_rate / 1200).quantize(Decimal("0.01"))
    if interest_in_balance:
        # A later month: the statement printed before it will show about the
        # projected balance, so that bill has to end $50 below it, with its own
        # interest on top. Still never less than the old statement asks.
        if debt.current_balance <= 0:
            return None
        interest = charged if charged is not None else rate_interest
        old = (debt.current_balance - max(st.new_balance - BELOW_STATEMENT, Decimal("0"))).quantize(Decimal("1"), rounding=ROUND_UP)
        floor = max((BELOW_STATEMENT + interest).quantize(Decimal("1"), rounding=ROUND_UP), old)
        return {"statement_balance": debt.current_balance, "statement_date": None, "interest": interest,
                "interest_from": "last statement" if charged is not None else "interest rate",
                "aim": max(debt.current_balance - BELOW_STATEMENT, Decimal("0")), "floor": floor}
    interest = charged if charged is not None else rate_interest
    aim = max(st.new_balance - BELOW_STATEMENT, Decimal("0"))
    floor = (debt.current_balance + interest - aim).quantize(Decimal("1"), rounding=ROUND_UP)
    if floor <= 0:
        return None
    return {"statement_balance": st.new_balance, "statement_date": st.period_end.isoformat(),
            "interest": interest, "interest_from": "last statement" if charged is not None else "interest rate",
            "aim": aim, "floor": floor}


MAXED_OUT = Decimal("90")      # % of a card's limit that counts as maxed out


def split_payments(cards, need, today=None, interest_in_balance=False):
    """What to pay each card this month so the cards come down by `need`: every
    card gets its minimum, then the rest goes to cards at 90%+ of their limit
    (enough to get each under 90%, the fullest first), then to the highest
    interest rate first (never more than a card owes). Cards without a limit just get their minimum.
    Every card gets at least enough to end $50 below its last statement."""
    floors = {c.id: statement_floor(c, today, interest_in_balance) for c in cards}
    pay = {c.id: min(max(c.minimum_payment, floors[c.id]["floor"] if floors[c.id] else 0),
                     c.current_balance + (floors[c.id]["interest"] if floors[c.id] else 0))
           for c in cards}
    left = need - sum((pay[c.id] for c in cards if c.credit_limit), Decimal("0"))
    # Cards still at 90% or more of their limit first (the fullest first), just enough to get
    # each under 90%: a maxed-out card weighs most on the credit score. Then highest rate first.
    limited = [c for c in cards if c.credit_limit]
    for c in sorted(limited, key=lambda c: -(c.current_balance / c.credit_limit)):
        if left <= 0:
            break
        under = (c.credit_limit * MAXED_OUT / 100).quantize(Decimal("1"), rounding=ROUND_DOWN) - 1   # whole dollars
        extra = min(left, max(c.current_balance - pay[c.id] - under, Decimal("0")))
        pay[c.id] += extra
        left -= extra
    for c in sorted(limited, key=lambda c: -c.annual_interest_rate):
        if left <= 0:
            break
        extra = min(left, c.current_balance - pay[c.id])
        pay[c.id] += extra
        left -= extra
    cards = sorted(cards, key=lambda c: -pay[c.id])            # the biggest payment first
    return [{"debt_id": c.id, "name": c.name, "pay": str(pay[c.id].quantize(Decimal("1"), rounding=ROUND_UP)),
             "minimum": str(c.minimum_payment), "extra": str(max(pay[c.id] - min(c.minimum_payment, c.current_balance), 0).quantize(Decimal("1"), rounding=ROUND_UP)),
             "due_day": c.due_day,
             # Why it's more than the minimum: it's gone up since the statement.
             "below_statement": {"statement_balance": str(floors[c.id]["statement_balance"]), "aim": str(floors[c.id]["aim"]),
                                 "at_least": str(floors[c.id]["floor"])} if floors[c.id] else None}
            for c in cards if pay[c.id] > 0]


def _brief(d):
    return {"id": d.id, "name": d.name, "rate": str(d.annual_interest_rate)} if d else None
