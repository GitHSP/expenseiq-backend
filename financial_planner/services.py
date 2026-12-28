# financial_planner/services.py
#
# Shared business logic used by both the DRF views (ChecklistItemToggleView)
# and the AI assistant's tools, so the two never drift out of sync.

from calendar import monthrange
from decimal import Decimal
from datetime import date

from django.utils import timezone

from activity.context import activity_context, log_activity

from .models import EmergencyFund

MONTH_NAMES = ["January", "February", "March", "April", "May", "June", "July",
               "August", "September", "October", "November", "December"]


def toggle_checklist_item(item, paid=None, adjust=True):
    """
    Toggle a ChecklistItem's is_completed flag and apply the same side
    effects the app has always had:
      - ticking ON a debt_min/debt_extra item with a linked debt reduces
        that debt's current_balance (and marks it paid off at zero)
      - ticking ON a savings item adds what was put in to the user's emergency
        fund (capped at the target)
    Unticking never triggers these side effects. `paid` (CAD) is what was
    actually paid when it differs from the planned amount, e.g. extra on a card.
    adjust=False marks it paid without touching the debt's balance (the next
    statement upload brings the real balance in).

    Returns (item, debt_updated_or_None, fund_updated_or_None) — the debt
    and fund are the actual model instances (callers serialize as needed).
    """
    user = item.monthly_plan.user

    was_completed = item.is_completed
    item.is_completed = not item.is_completed
    item.completed_at = timezone.now() if item.is_completed else None
    item.paid_amount = paid if item.is_completed else None
    item.balance_adjusted = adjust if item.is_completed else True
    item.save()

    debt_updated = None
    fund_updated = None

    if not (item.is_completed and not was_completed):
        return item, debt_updated, fund_updated

    # The balance changes below are logged with this as their reason.
    with activity_context(reason=f'Ticked "{item.label}"'):

        if (
            adjust and
            item.linked_debt and
            (item.amount or paid) and
            item.category in ["debt_min", "debt_extra"]
        ):
            debt = item.linked_debt
            reduction = Decimal(str(paid if paid is not None else item.amount))
            debt.current_balance = max(
                Decimal("0.00"),
                debt.current_balance - reduction
            )
            if (paid is None and debt.original_currency and item.original_currency == debt.original_currency
                    and item.original_amount is not None and debt.original_current_balance is not None):
                # Paid in the debt's own currency: take off exactly that (₹30,000).
                debt.original_current_balance = max(Decimal("0.00"), debt.original_current_balance - item.original_amount)
                debt._originals_given = True
            if debt.current_balance == Decimal("0.00"):
                debt.is_active = False
                debt.paid_off_date = date.today()
            debt.save()
            debt_updated = debt

        if item.category == "savings" and (item.amount or paid):
            try:
                fund = EmergencyFund.objects.get(user=user)
                fund.current_balance = min(
                    fund.current_balance + Decimal(str(paid if paid is not None else item.amount)),
                    fund.target_amount
                )
                fund.save()
                fund_updated = fund
            except EmergencyFund.DoesNotExist:
                pass

    return item, debt_updated, fund_updated


def recalculate_avalanche_order(user):
    """
    Re-rank a user's active debts (1 = pay off first). By default by APR,
    highest first, with ties going to the smaller balance (freed up sooner).
    If the user has set their own order (Debt.priority), that wins; debts
    without one follow, by APR.
    """
    from django.db.models import F
    from .models import Debt
    active = Debt.objects.filter(user=user, is_active=True)
    if active.filter(priority__isnull=False).exists():
        debts = active.order_by(F("priority").asc(nulls_last=True), '-annual_interest_rate', 'current_balance')
    else:
        debts = active.order_by('-annual_interest_rate', 'current_balance')
    for i, debt in enumerate(debts, start=1):
        debt.avalanche_order = i
        debt.save(update_fields=['avalanche_order'])


# ─────────────────────────────────────────────
# Monthly checklist
#
# A month's checklist is built from the user's sources of truth:
#   - an emergency-fund transfer (until the fund is full)
#   - every active RecurringItem (rent, bills, income...)
#   - a payment for every active debt, plus an EXTRA avalanche payment
#     on the top-priority debt
# Items the user adds by hand are one-offs for that month and are never
# touched by a sync.
# ─────────────────────────────────────────────

GENERATED_DEBT_CATEGORIES = ("debt_min", "debt_extra")


def paydays(rec, year, month):
    """Dates in the month a weekly/biweekly item comes, counted from its anchor date."""
    from calendar import monthrange
    from datetime import date as _date, timedelta
    step = {"weekly": 7, "biweekly": 14}.get(rec.frequency)
    if not step or not rec.anchor_date:
        return []
    first, last = _date(year, month, 1), _date(year, month, monthrange(year, month)[1])
    k = -((rec.anchor_date - first).days // step)          # first k with anchor + k*step >= first
    d = rec.anchor_date + timedelta(days=k * step)
    # Pay: the anchor is any known payday (counted both ways). A bill or a
    # transfer: the anchor is its first payment, so nothing comes before it.
    start = first if getattr(rec, "category", "income") == "income" else max(first, rec.anchor_date)
    out = []
    while d <= last:
        if d >= start:
            out.append(d)
        d += timedelta(days=step)
    return out


BONUS_PAY_LABEL = "Emergency fund — bonus paycheque"


def _generated_key(item):
    """Identify which source a checklist item was generated from (None = manual)."""
    if item.recurring_item_id:
        if item.recurring_item and item.recurring_item.frequency in ("weekly", "biweekly"):
            return ("recurring", item.recurring_item_id, item.due_day)     # one per payday
        return ("recurring", item.recurring_item_id)
    if item.category == "savings":
        if item.label.startswith(BONUS_PAY_LABEL):
            return ("bonus_pay", item.due_day)                               # one per bonus payday
        return ("savings",)
    if item.category in GENERATED_DEBT_CATEGORIES and item.linked_debt_id:
        return (item.category, item.linked_debt_id)
    return None


def _balance_set_since(user, debt_id, when):
    """The debt's balance was typed in (by the user or Aurora) after `when`: that
    balance is what's owed now, so it already has any payment made before it.
    (Ticking, interest and statement imports don't count.)"""
    from activity.models import ActivityLog
    for log in ActivityLog.objects.filter(user=user, area="debt", object_id=debt_id, action="updated",
                                          source__in=("app", "assistant"), created_at__gt=when):
        if log.reason:
            continue                                   # ticking, a statement change, etc.: not typed in
        if any(c.get("field") == "current_balance" for c in (log.changes or [])):
            return True
    return False


def still_to_come_off(user, today=None):
    """This month's debt payments the balance doesn't show yet: unticked ones, and
    ticked ones whose payment hasn't reached the balance. {debt_id: [(label, amount, ticked)]}"""
    from .once import fact
    today = today or timezone.localdate()
    return fact(("still to come off", user.pk, today), lambda: _still_to_come_off(user, today))


def _still_to_come_off(user, today):
    from expenses.models import Statement
    from .models import ChecklistItem, Debt
    debts = {d.id: d for d in Debt.objects.filter(user=user, is_active=True)}
    out = {}
    items = ChecklistItem.objects.filter(monthly_plan__user=user, monthly_plan__year=today.year,
                                         monthly_plan__month=today.month, category__in=("debt_min", "debt_extra"),
                                         linked_debt_id__in=list(debts))
    for item in items:
        amount = item.paid_amount if item.is_completed and item.paid_amount else item.amount
        if not amount:
            continue
        if item.is_completed:
            if item.balance_adjusted:
                continue                               # already off the balance
            last = (Statement.objects.filter(account__debt_id=item.linked_debt_id, new_balance__isnull=False)
                    .order_by("-period_end").values_list("period_end", flat=True).first())
            if last and item.completed_at and last >= timezone.localtime(item.completed_at).date():
                continue                               # a statement since then has it
            if item.completed_at and _balance_set_since(user, item.linked_debt_id, item.completed_at):
                continue                               # the balance was set by hand since: it has it
        out.setdefault(item.linked_debt_id, []).append((item.label, amount, item.is_completed))
    return out


def projected_balances(user, today=None):
    """Each debt's balance at the start of next month: what's still to come off
    this month (unpaid payments, and paid ones the balance doesn't show yet),
    then a month of interest. {debt_id: balance}"""
    from .models import Debt
    today = today or timezone.localdate()
    debts = {d.id: d for d in Debt.objects.filter(user=user, is_active=True)}
    bal = {i: d.current_balance for i, d in debts.items()}
    for debt_id, rows in still_to_come_off(user, today).items():
        bal[debt_id] -= sum((a for _, a, _ in rows), Decimal("0.00"))
    out = {}
    for i, d in debts.items():
        b = max(bal[i], Decimal("0.00"))
        out[i] = (b + (b * d.monthly_interest_rate).quantize(Decimal("0.01"))) if d.annual_interest_rate > 0 else b
    return out


def recurring_end(rec):
    """The last day a recurring payment is due: its own ends_on, or the last
    payment of the RD, chit or insurance it pays for (whichever comes first)."""
    from .investments import last_payment_date
    ends = [rec.ends_on] if rec.ends_on else []
    for inv in rec.investments.all():
        if inv.is_active:
            d = last_payment_date(inv)
            if d:
                ends.append(d)
    return min(ends) if ends else None


def _desired_items(user, year=None, month=None, balances=None):
    """The month's items (see _planned_items), with any one-month changes the user
    picked to cover a short month (MonthChange; shortfall.py) applied."""
    desired, top_debt = _planned_items(user, year, month, balances)
    if year and month:
        from .shortfall import apply_month_changes
        desired = apply_month_changes(user, year, month, desired)
    return desired, top_debt


def _planned_items(user, year=None, month=None, balances=None):
    """Return [(key, fields)] for everything this month's checklist should contain.
    `balances` ({debt_id: balance}) plans from projected balances instead of
    today's (next month's preview)."""
    from .models import Debt, RecurringItem

    def projected(debt):
        if balances is not None and debt.id in balances:
            debt.current_balance = balances[debt.id]          # in memory only
        return debt

    desired = []

    from .once import looking_ahead, once
    fund = once(("fund", user.pk), lambda: EmergencyFund.objects.filter(user=user).first())
    from .investments import fund_is_linked
    if fund and not fund.is_funded and fund.monthly_contribution > 0 and not fund_is_linked(user):
        desired.append((("savings",), dict(
            label="Emergency Savings — transfer FIRST on pay day",
            amount=fund.monthly_contribution, due_day=1,
            category="savings", is_auto_debit=False,
        )))

    from .pay_hours import load, pay_for
    hourly = load(user, expected_only=True)      # incomes planned from the hours typed in
    paid_by_recurring = set()      # debts whose payment is a recurring item
    for rec in once(("recurring", user.pk), lambda: list(
            RecurringItem.objects.filter(user=user, is_active=True).select_related("debt").prefetch_related("investments"))):
        ends = once(("ends", rec.pk), lambda: recurring_end(rec))
        if ends and year and month and (year, month) > (ends.year, ends.month):
            continue                                       # ended: nothing more to pay
        common = dict(amount=rec.amount, original_amount=rec.original_amount,
                      original_currency=rec.original_currency, category=rec.category,
                      is_auto_debit=rec.is_auto_debit, recurring_item=rec)
        due_day = rec.due_day
        if rec.debt_id and rec.category != "income":
            # A card's due day comes from its statements; it wins over the
            # day typed on the recurring item, so the list and alerts agree.
            due_day = rec.debt.due_day or rec.due_day
            debt = projected(rec.debt)
            if not debt.is_active or debt.current_balance <= 0:
                continue                                   # paid off: nothing more to pay
            paid_by_recurring.add(debt.id)
            amount = min(rec.amount, debt.current_balance)
            common.update(category="debt_min", linked_debt=debt, amount=amount,
                          original_amount=rec.original_amount if amount == rec.amount else None,
                          original_currency=rec.original_currency if amount == rec.amount else "")
        if rec.frequency in ("weekly", "biweekly") and year and month:
            # One item per payday that month (2 or 3 for biweekly).
            for d in paydays(rec, year, month):
                if ends and d > ends:
                    continue
                fields = dict(label=f"{rec.label} ({d:%b} {d.day})", due_day=d.day, **common)
                if rec.category == "income" and rec.id in hourly:
                    p = pay_for(rec, *hourly[rec.id], d)
                    if p["entered"]:
                        fields.update(amount=p["amount"], original_amount=None, original_currency="",
                                      pay_weeks=p["weeks"])
                desired.append((("recurring", rec.id, d.day), fields))
            continue
        step = RecurringItem.MONTH_STEP.get(rec.frequency)
        if step:
            # Every 3/6/12 months from its first payment: only in those months.
            a = rec.anchor_date
            if not (year and month and a):
                continue
            gap = (year - a.year) * 12 + month - a.month
            if gap < 0 or gap % step:
                continue
            due_day = due_day or a.day
        label = f"{rec.label} (estimate)" if rec.frequency == "varies" else rec.label
        desired.append((("recurring", rec.id), dict(label=label, due_day=due_day, **common)))

    debts = [d for d in (projected(d) for d in once(("owed", user.pk), lambda: list(
                 Debt.objects.filter(user=user, is_active=True, current_balance__gt=0).order_by("avalanche_order"))))
             if d.current_balance > 0]
    for debt in debts:
        if debt.id in paid_by_recurring:
            continue                                       # its recurring payment is on the list already
        suffix = "minimum payment" if debt.debt_type == "credit_card" else "payment"
        desired.append((("debt_min", debt.id), dict(
            label=f"{debt.name} {suffix}",
            amount=min(debt.minimum_payment, debt.current_balance),
            original_amount=(min(debt.original_minimum_payment, debt.original_current_balance)
                             if debt.original_currency and debt.original_minimum_payment is not None
                             and debt.original_current_balance is not None else None),
            original_currency=debt.original_currency if debt.original_minimum_payment is not None else "",
            due_day=debt.due_day, category="debt_min",
            is_auto_debit=False, linked_debt=debt,
        )))

    # Every card pays at least enough to end $50 below its last statement,
    # with the next bill's interest included (whichever way the cards are paid).
    from .usage_plan import get_strategy, statement_floor
    double = bool(year and month) and get_strategy(user) == "double"
    rule_planned = {}                     # double minimums: each card's payment as the usage plan would have it
    for debt in debts:
        if debt.debt_type != "credit_card":
            continue
        # Planning a later month from projected balances: its interest is in them already.
        floor = statement_floor(debt, interest_in_balance=balances is not None)
        row = next((f for _, f in desired
                    if f["category"] == "debt_min" and f.get("linked_debt") is not None and f["linked_debt"].id == debt.id), None)
        if row is None:
            continue
        if not floor:
            rule_planned[debt.id] = row["amount"]
            continue
        want = min(floor["floor"], debt.current_balance + floor["interest"])
        rule_planned[debt.id] = max(row["amount"], want)
        if double:
            continue                                       # twice the bank minimum instead (below)
        if want > row["amount"]:
            row["amount"] = want
            # A later month: an estimate until that month's statement is uploaded.
            row["label"] = (f"{debt.name} payment (expected: $50 below next statement)" if balances is not None
                            else f"{debt.name} payment ($50 below statement)")
            row["original_amount"], row["original_currency"] = None, ""

    # Payments already ticked this month stay as they were paid (ticked items never
    # change), so what's left over counts what was really paid, not what the plan
    # would ask for now (e.g. after switching how the cards are paid mid-month).
    ticked_elsewhere = Decimal("0.00")
    paid = {}
    from .models import ChecklistItem
    if year and month and (not looking_ahead() or (year, month) in once(("ticked months", user.pk), lambda: set(
            ChecklistItem.objects.filter(monthly_plan__user=user, is_completed=True)
            .values_list("monthly_plan__year", "monthly_plan__month")))):
        for it in ChecklistItem.objects.filter(monthly_plan__user=user, monthly_plan__year=year,
                                               monthly_plan__month=month, is_completed=True).exclude(category="income"):
            key = _generated_key(it)
            if key is not None:
                paid[key] = paid.get(key, Decimal("0.00")) + (it.paid_amount if it.paid_amount is not None else (it.amount or Decimal("0.00")))

    # A bonus paycheque (the third biweekly one) goes to the emergency fund on its payday
    # until the fund is full; then it's part of what's left over for the debts. Never more
    # than the bank can spare before the next payday (bonus_hold.py), nor than the user's limit.
    kept = Decimal("0.00")                 # what stays in the bank: it isn't extra for the debts
    if year and month:
        from .bonus_hold import can_move, keeping_all, record
        room = max(fund.target_amount - fund.current_balance, Decimal("0.00")) if fund else Decimal("0.00")
        # Never more than the month has left after its payments: in a 3-paycheque month
        # the every-2-weeks payments come a third time too, and the bonus pays for those first.
        left = (sum((f["amount"] for _, f in desired if f["category"] == "income"), Decimal("0.00"))
                - sum((f["amount"] for _, f in desired if f["category"] != "income"), Decimal("0.00")))
        for day, amount in extra_paycheques(user, desired, main_only=True):
            could = min(amount, max(left, Decimal("0.00")))
            left -= could
            payday = date(year, month, day)
            done = paid.get(("bonus_pay", day))                     # moved and ticked: stays as it was
            if keeping_all() and done is None:
                kept += could
                continue
            can = None
            if could > 0 and not keeping_all():
                from .usage_plan import leftover_debt
                to = leftover_debt(user) if double else (debts[0] if debts else None)
                due = min(to.due_day, monthrange(year, month)[1]) if to is not None and to.due_day else None
                can = can_move(user, payday, date(year, month, due) if due else None)
            for_fund = min(could, room)
            put, held = for_fund, Decimal("0.00")
            if done is not None:
                put, for_fund = done, (min(done, could) if room <= 0 else could)
            else:
                if fund and fund.bonus_limit is not None:
                    put = min(put, fund.bonus_limit)
                if can and can[0] < put:
                    held = put - can[0]
                    put = can[0]
            to_debt = could - for_fund
            if can:
                spare = max(can[1] - (put if done is None else Decimal("0.00")), Decimal("0.00"))
                held += max(to_debt - spare, Decimal("0.00"))
                to_debt = min(to_debt, spare)
            kept += max(could - put - to_debt, Decimal("0.00"))
            if done is None:
                record(payday, amount, put, to_debt, held, can[2] if can else None)
            if put <= 0:
                continue
            room -= put if done is None else Decimal("0.00")
            label = f"{BONUS_PAY_LABEL} ({payday:%b} {day})"
            if held > 0:
                label += f", ${held:,.0f} kept for bills before {can[2]:%b} {can[2].day}"
            desired.append((("bonus_pay", day), dict(
                label=label, amount=put, due_day=day, category="savings", is_auto_debit=False,
            )))

    if paid:
        keys = set()
        for key, f in desired:
            keys.add(key)
            if key in paid and f["category"] != "income":
                f["amount"] = paid[key]
        ticked_elsewhere = sum((v for k, v in paid.items() if k not in keys), Decimal("0.00"))   # e.g. a card paid off since

    # Double minimums: every card pays twice its bank minimum, and at least the base the
    # user set (never more than it owes). A card already paid this month stays as it was paid.
    if double:
        from .usage_plan import double_base
        base = double_base(user)
        for debt in debts:
            if debt.debt_type != "credit_card":
                continue
            twice = debt.minimum_payment * 2
            want = min(max(twice, base), debt.current_balance)
            how = "double the minimum" if twice >= base else f"at least ${base:,.0f} a card"
            if any(key in paid for key, f in desired if f.get("linked_debt") is not None and f["linked_debt"].id == debt.id
                   and f["category"] in ("debt_min", "debt_extra")):
                continue
            rows = [f for _, f in desired if f.get("linked_debt") is not None and f["linked_debt"].id == debt.id
                    and f["category"] in ("debt_min", "debt_extra")]
            have = sum((f["amount"] for f in rows), Decimal("0.00"))
            row = next((f for f in rows if f["category"] == "debt_min"), None)
            if want <= have:
                continue
            if row is not None:
                row["amount"] += want - have
                row["label"] = f"{debt.name} payment ({how})"
                row["original_amount"], row["original_currency"] = None, ""
            else:
                desired.append((("debt_extra", debt.id), dict(
                    label=f"{debt.name} payment ({how})", amount=want - have, due_day=debt.due_day,
                    category="debt_extra", is_auto_debit=False, linked_debt=debt)))

    # Whatever is left after every planned payment goes to the avalanche target.
    income = sum((f["amount"] for _, f in desired if f["category"] == "income"), Decimal("0.00"))
    outgoing = sum((f["amount"] for _, f in desired if f["category"] != "income"), Decimal("0.00"))
    surplus = max(income - outgoing - ticked_elsewhere - kept, Decimal("0.00"))

    top_debt = debts[0] if debts else None

    # Paying by the usage targets: each card gets what it needs on top of its
    # planned payment to be under this month's target (no target that month:
    # back to avalanche).
    from .usage_plan import usage_extras
    if double:
        # What's left over goes to the one debt picked for it (not the cards, not the EMIs).
        from .usage_plan import leftover_debt
        picked = leftover_debt(user)
        target = next((d for d in debts if picked and d.id == picked.id), None)
        if target:
            planned = sum((f["amount"] for _, f in desired if f.get("linked_debt") is not None
                           and f["linked_debt"].id == target.id and f["category"] in ("debt_min", "debt_extra")),
                          Decimal("0.00"))
            # The cards' budget stays what the usage plan asks for this month; they pay double
            # their minimums and the difference goes to the loan. No usage target that month:
            # everything left over goes to it.
            give = surplus
            extras_by_rule = usage_extras(user, year, month, rule_planned, balances)
            if extras_by_rule is not None:
                ids = {d.id for d in debts if d.debt_type == "credit_card"}
                rule_total = sum(rule_planned.values(), Decimal("0.00")) + sum((e for e, _ in extras_by_rule.values()), Decimal("0.00"))
                cards_total = sum((f["amount"] for _, f in desired if f.get("linked_debt") is not None
                                   and f["linked_debt"].id in ids and f["category"] in ("debt_min", "debt_extra")), Decimal("0.00"))
                give = min(surplus, max(rule_total - cards_total, Decimal("0.00")))
            desired.append((("debt_extra", target.id), dict(
                label=(f"{target.name} — EXTRA payment (card plan budget less double minimums)" if extras_by_rule is not None
                       else f"{target.name} — EXTRA payment (left over after double card minimums)"),
                amount=max(min(give, target.current_balance - planned), Decimal("0.00")),
                due_day=target.due_day, category="debt_extra", is_auto_debit=False, linked_debt=target)))
        return desired, target or top_debt
    extras = None
    if year and month and get_strategy(user) == "usage":
        planned = {}
        for _, f in desired:
            if f.get("linked_debt") is not None and f["category"] == "debt_min":
                planned[f["linked_debt"].id] = planned.get(f["linked_debt"].id, Decimal("0")) + f["amount"]
        extras = usage_extras(user, year, month, planned, balances)
    if extras is not None:
        # One payment per card for the whole planned amount.
        for debt in debts:
            if debt.id not in extras:
                continue
            extra, target = extras[debt.id]
            row = next((f for _, f in desired
                        if f["category"] == "debt_min" and f.get("linked_debt") is not None and f["linked_debt"].id == debt.id), None)
            if row is None:
                desired.append((("debt_extra", debt.id), dict(
                    label=f"{debt.name} payment (plan: cards under {target}%)",
                    amount=min(extra, debt.current_balance), due_day=debt.due_day, category="debt_extra",
                    is_auto_debit=False, linked_debt=debt,
                )))
                continue
            row["amount"] = min(row["amount"] + extra, debt.current_balance)
            row["label"] = f"{debt.name} payment (plan: cards under {target}%)"
            row["original_amount"], row["original_currency"] = None, ""
        return desired, top_debt

    # The surplus first takes any card at 90%+ of its limit to just under 90% (the
    # fullest first: a maxed-out card weighs most on the credit score), as the usage
    # plan does; what's left goes to the avalanche target below.
    from .usage_plan import MAXED_OUT, statement_floor as _floor
    from decimal import ROUND_DOWN, ROUND_UP
    def card_row(debt):
        return next((f for _, f in desired
                     if f["category"] == "debt_min" and f.get("linked_debt") is not None and f["linked_debt"].id == debt.id), None)
    cards = [d for d in debts if d.debt_type == "credit_card" and d.credit_limit and card_row(d) is not None]
    def after(d):
        fl = _floor(d, interest_in_balance=balances is not None)
        return d.current_balance + (fl["interest"] if fl else Decimal("0")) - card_row(d)["amount"]
    for debt in sorted(cards, key=lambda d: -(after(d) / d.credit_limit)):
        if surplus <= 0:
            break
        under = (debt.credit_limit * MAXED_OUT / 100).quantize(Decimal("1"), rounding=ROUND_DOWN) - 1
        if after(debt) * 100 < debt.credit_limit * MAXED_OUT:
            continue
        row = card_row(debt)
        extra = min(surplus, max(after(debt) - under, Decimal("0")).quantize(Decimal("1"), rounding=ROUND_UP),
                    debt.current_balance - row["amount"])
        if extra <= 0:
            continue
        row["amount"] += extra
        row["label"] = f"{debt.name} payment (to get under {MAXED_OUT:.0f}% of the limit)"
        row["original_amount"], row["original_currency"] = None, ""
        surplus -= extra

    # A 0% debt only gets the extra when the user put it first themselves
    # (e.g. money borrowed from a friend); highest-interest-first skips it.
    own_order = any(d.priority is not None for d in debts)
    if top_debt and (top_debt.annual_interest_rate > 0 or own_order):
        desired.append((("debt_extra", top_debt.id), dict(
            label=f"{top_debt.name} — EXTRA avalanche payment (all surplus)",
            # Never more than what's left after its planned payment.
            amount=max(min(surplus, top_debt.current_balance - sum(
                (f["amount"] for _, f in desired
                 if f["category"] == "debt_min" and f.get("linked_debt") is not None and f["linked_debt"].id == top_debt.id),
                Decimal("0.00"))), Decimal("0.00")),
            due_day=top_debt.due_day, category="debt_extra",
            is_auto_debit=False, linked_debt=top_debt,
        )))

    return desired, top_debt


def extra_paycheques(user, desired, main_only=False):
    """The paycheques past the regular 2 a month (biweekly) or 4 (weekly) in a month's
    items: [(day, amount CAD)]. A bonus a couple of months a year, not planned on
    (outlook.PAY_PER_MONTH). main_only: only the main paycheque's (the income with the
    biggest single amount, as Cash flow's paydays), not a small side income's."""
    from .models import RecurringItem
    from .outlook import PAY_PER_MONTH
    from .once import once
    regular = once(("regular pay", user.pk), lambda: dict(
        RecurringItem.objects.filter(user=user, category="income", frequency__in=PAY_PER_MONTH).values_list("id", "frequency")))
    if main_only:
        pays = [(f["amount"], rest[0]) for (kind, *rest), f in desired
                if kind == "recurring" and f["category"] == "income" and rest]
        main = max(pays)[1] if pays else None
        regular = {k: v for k, v in regular.items() if k == main}
    seen, out = {}, []
    for (kind, *rest), f in sorted(desired, key=lambda kf: kf[1].get("due_day") or 0):
        if kind == "recurring" and f["category"] == "income" and rest and rest[0] in regular:
            seen[rest[0]] = seen.get(rest[0], 0) + 1
            if seen[rest[0]] > PAY_PER_MONTH[regular[rest[0]]]:
                out.append((f["due_day"], f["amount"]))
    return out


def preview_next_month(user, today=None):
    """What next month's checklist will hold, from today's recurring items and
    debts. Read-only: no plan is created and no interest is applied."""
    today = today or timezone.localdate()
    year, month = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
    # From the balances as they'll be next month, so this month's payments
    # aren't asked for again.
    balances = projected_balances(user, today)
    desired, top_debt = _desired_items(user, year, month, balances)
    income, payments, extra, extra_to, extras = [], [], Decimal("0.00"), [], []
    # A third biweekly (fifth weekly) paycheque a couple of months a year: a bonus.
    extra_pay = sum((a for _, a in extra_paycheques(user, desired)), Decimal("0.00"))
    per_debt = {}                                # debt id -> everything planned to it (minimum + extra)
    for (kind, *_), f in desired:
        if f.get("linked_debt") is not None and f["category"] in ("debt_min", "debt_extra"):
            per_debt[f["linked_debt"].id] = per_debt.get(f["linked_debt"].id, Decimal("0.00")) + f["amount"]
        if kind == "debt_extra":
            extra += f["amount"]
            extra_to.append(f["linked_debt"].name)
            if f["amount"] > 0:
                extras.append({"label": f["label"], "amount": f["amount"], "due_day": f["due_day"],
                               "category": "debt_extra", "is_auto_debit": False})
            continue
        row = {"label": f["label"], "amount": f["amount"], "due_day": f["due_day"],
               "category": f["category"], "is_auto_debit": f["is_auto_debit"],
               "original_amount": f.get("original_amount"), "original_currency": f.get("original_currency") or ""}
        (income if f["category"] == "income" else payments).append(row)
    payments.sort(key=lambda r: (r["due_day"] or 99, r["label"]))
    income.sort(key=lambda r: (r["due_day"] or 99, r["label"]))
    income_total = sum((r["amount"] for r in income), Decimal("0.00"))
    payments_total = sum((r["amount"] for r in payments), Decimal("0.00"))
    return {
        "year": year, "month": month,
        "income": income, "payments": payments, "per_debt": per_debt,
        "income_total": income_total, "payments_total": payments_total,
        "left_over": income_total - payments_total,
        "extra_paycheques": extra_pay,
        "extra_to": ", ".join(extra_to) if extra > 0 else "",
        "extra": extra,
        "extras": extras,                         # the extra payments as rows (not in payments/payments_total)
        "card_usage": _card_usage_after(user, year, month, balances, desired, today),
    }


def _card_usage_after(user, year, month, balances, desired, today):
    """The cards' share of their limits at the start of the month (projected)
    and after the month's planned payments, next to that month's usage target;
    `expected` adds the usual card spending (card_forecast.py; None without statements)."""
    from .card_forecast import expected_end, usual_spending
    from .models import Debt
    from .usage_plan import UsageTarget, get_strategy
    cards = [c for c in Debt.objects.filter(user=user, debt_type="credit_card", is_active=True) if c.credit_limit]
    limit = sum((c.credit_limit for c in cards), Decimal("0"))
    if not limit:
        return None
    ids = {c.id for c in cards}
    before = sum((balances.get(c.id, c.current_balance) for c in cards), Decimal("0"))
    paid = sum((f["amount"] for _, f in desired
                if f.get("linked_debt") is not None and f["linked_debt"].id in ids
                and f["category"] in ("debt_min", "debt_extra")), Decimal("0"))
    after = max(before - paid, Decimal("0"))
    from .usage_plan import target_for
    t = target_for(user, date(year, month, 1))
    spending, unknown = usual_spending(user, cards, today)
    pct = lambda v: float((v / limit * 100).quantize(Decimal("0.1")))
    return {"before": pct(before), "after": pct(after), "target": t,
            "strategy": get_strategy(user), "balance_after": str(after.quantize(Decimal("0.01"))),
            "limit": str(limit), "expected": expected_end(spending, unknown, after, limit, t, year, month)}


def _update_plan_totals(plan, desired):
    totals = {"income": Decimal("0.00"), "fixed": Decimal("0.00"),
              "debt": Decimal("0.00"), "savings": Decimal("0.00")}
    extra = Decimal("0.00")
    for (kind, *_), f in desired:
        if f["category"] == "income":
            totals["income"] += f["amount"]
        elif kind == "debt_min" or f["category"] == "debt_min":
            totals["debt"] += f["amount"]
        elif kind == "debt_extra":
            extra += f["amount"]
        elif kind == "savings":
            totals["savings"] += f["amount"]
        else:
            totals["fixed"] += f["amount"]

    plan.total_income = totals["income"]
    plan.total_fixed_expenses = totals["fixed"]
    plan.total_debt_payments = totals["debt"]
    plan.emergency_fund_contribution = totals["savings"]
    plan.surplus_to_avalanche = extra
    plan.save(update_fields=[
        "total_income", "total_fixed_expenses", "total_debt_payments",
        "emergency_fund_contribution", "surplus_to_avalanche", "updated_at",
    ])


def sync_month_checklist(plan):
    """
    Bring a month's generated checklist items in line with the user's
    recurring items, debts and emergency fund:
      - missing items are created
      - unticked items are updated to match their source
      - unticked items whose source was removed/paid off are deleted
    Ticked items are left alone (they're history), as are manual items.
    Returns (items_in_sync_order, top_debt_or_None).
    """
    from .models import ChecklistItem

    desired, top_debt = _desired_items(plan.user, plan.year, plan.month)

    existing = {}
    for item in plan.checklist_items.all():
        key = _generated_key(item)
        if key is None:
            continue
        if key in existing and not item.is_completed:
            item.delete()  # duplicate from an older generator
            continue
        existing.setdefault(key, item)

    result = []
    wanted_keys = set()
    for sort_order, (key, fields) in enumerate(desired, start=1):
        if fields["category"] == "income":
            continue      # income counts toward the plan's totals but isn't a checklist item
        wanted_keys.add(key)
        item = existing.get(key)
        if item is None:
            item = ChecklistItem.objects.create(monthly_plan=plan, sort_order=sort_order, **fields)
        elif not item.is_completed:
            for name, value in fields.items():
                setattr(item, name, value)
            item.sort_order = sort_order
            item.save()
        result.append(item)

    for key, item in existing.items():
        if key not in wanted_keys and (not item.is_completed or item.category == "income"):
            item.delete()   # (ticked income goes too: income left the checklist, ticking it did nothing)

    _update_plan_totals(plan, desired)
    return result, top_debt


def _apply_monthly_interest(user, months, label=""):
    """Add `months` months of interest to every active debt (compounded monthly).
    Every debt, cards included: statements don't set the Planner's balance,
    so without this it would look lower than what's really owed."""
    from .models import Debt
    debts = list(Debt.objects.filter(user=user, is_active=True))
    reason = f"Monthly interest{f' ({label})' if label else ''}" + (f" × {months} months" if months > 1 else "")
    with activity_context(source="system", reason=reason):
        for debt in debts:
            if months <= 0 or debt.annual_interest_rate <= 0:
                continue
            fields = ["current_balance", "updated_at"]
            for _ in range(months):
                debt.current_balance += (debt.current_balance * debt.monthly_interest_rate).quantize(Decimal("0.01"))
                if debt.original_currency and debt.original_current_balance is not None:
                    # Same interest on the balance in the currency it's paid in.
                    debt.original_current_balance += (debt.original_current_balance * debt.monthly_interest_rate).quantize(Decimal("0.01"))
            if debt.original_currency and debt.original_current_balance is not None:
                debt._originals_given = True
                fields.append("original_current_balance")
            debt.save(update_fields=fields)
    return debts


def get_or_create_month_plan(user, year, month):
    """
    Return (plan, rolled_over). Creating a month's plan for a user who
    already has an earlier plan rolls them over: one month of interest is
    applied per month since that plan, and the new checklist is built from
    their recurring items and debts. Each month is created exactly once,
    so interest is never applied twice.
    """
    from django.db import IntegrityError, transaction
    from django.db.models import Q
    from .models import MonthlyPlan

    plan = MonthlyPlan.objects.filter(user=user, year=year, month=month).first()
    if plan:
        return plan, False

    with transaction.atomic():
        previous = (
            MonthlyPlan.objects
            .filter(user=user)
            .filter(Q(year__lt=year) | Q(year=year, month__lt=month))
            .order_by("-year", "-month")
            .first()
        )
        try:
            with transaction.atomic():
                plan = MonthlyPlan.objects.create(user=user, year=year, month=month)
        except IntegrityError:
            # Another request created it first.
            return MonthlyPlan.objects.get(user=user, year=year, month=month), False

        if previous:
            gap = (year * 12 + month) - (previous.year * 12 + previous.month)
            _apply_monthly_interest(user, gap, f"{MONTH_NAMES[month - 1]} {year}")
        sync_card_dates(user)
        items, _ = sync_month_checklist(plan)
        log_activity(
            user, "plan", "started", f"{MONTH_NAMES[month - 1]} {year}", object_id=plan.id,
            details={"items": len(items), "rolled_over": previous is not None},
            source="system", reason="",
        )

    return plan, previous is not None


def get_or_create_current_plan(user):
    now = timezone.now()
    return get_or_create_month_plan(user, now.year, now.month)


def sync_current_month(user):
    """Re-sync this month's checklist, if this month's plan exists yet."""
    from .models import MonthlyPlan
    now = timezone.now()
    plan = MonthlyPlan.objects.filter(user=user, year=now.year, month=now.month).first()
    if plan:
        sync_month_checklist(plan)


def delete_recurring_item(item):
    """
    Delete a recurring item along with its unticked checklist items (ticked
    ones are kept as history). Done before the delete because the FK is
    SET_NULL, which would otherwise turn them into "manual" items.
    """
    user = item.user
    item.checklist_items.filter(is_completed=False).delete()
    item.delete()
    sync_current_month(user)


def delete_debt(debt):
    """Delete a debt and its unticked checklist payments (same reason as above)."""
    user = debt.user
    debt.checklist_items.filter(is_completed=False).delete()
    debt.delete()
    recalculate_avalanche_order(user)
    sync_current_month(user)


def sync_card_dates(user):
    """Every card's due day, minimum and limit from its newest statement
    (linking the card to its Planner debt if it isn't yet)."""
    from expenses.card_debts import sync_debt
    from expenses.models import Account
    for account in Account.objects.filter(user=user, kind="credit_card", closed=False):
        sync_debt(account)


def generate_checklist(user):
    """
    (Re)build this month's checklist from the user's recurring items and
    debts. Returns (plan, items, top_debt_or_None) or raises ValueError if
    there is nothing to build from.
    """
    from .models import Debt, RecurringItem

    if not (
        Debt.objects.filter(user=user, is_active=True).exists()
        or RecurringItem.objects.filter(user=user, is_active=True).exists()
    ):
        raise ValueError("Nothing to build a checklist from. Add debts or recurring payments first.")

    sync_card_dates(user)
    plan, _ = get_or_create_current_plan(user)
    items, top_debt = sync_month_checklist(plan)
    return plan, items, top_debt


def rollover_month(user):
    """
    Create next month's plan early (applying its interest now). Returns
    (new_plan, debts) or raises ValueError if it already exists.
    """
    from .models import Debt, MonthlyPlan

    now = timezone.now()
    next_month = now.month + 1 if now.month < 12 else 1
    next_year = now.year if now.month < 12 else now.year + 1

    if MonthlyPlan.objects.filter(user=user, year=next_year, month=next_month).exists():
        raise ValueError(f"Plan for {next_year}-{next_month:02d} already exists")

    new_plan, _ = get_or_create_month_plan(user, next_year, next_month)
    return new_plan, Debt.objects.filter(user=user, is_active=True)


def refresh_average_pay(user, only=None):
    """Keep pay or a bill that changes every time at the average of its last few
    lines in the uploaded statements (RecurringItem.average_from). A shared bill
    averages the user's share of it."""
    from django.db.models import Q
    from expenses.models import MerchantRule, StatementTransaction
    from expenses.rules import bill_share
    from .models import RecurringItem
    items = RecurringItem.objects.filter(user=user).exclude(average_from="")
    bill_rules = list(MerchantRule.objects.filter(user=user, treat_as="bill"))
    if only is not None:
        items = items.filter(pk=only.pk)
    changed = False
    for rec in items:
        words = rec.average_from.strip()
        lines = StatementTransaction.objects.filter(user=user).filter(
            Q(description__icontains=words) | Q(title__icontains=words))
        lines = lines.filter(amount__gt=0).exclude(kind="not_income") if rec.category == "income" else lines.filter(amount__lt=0)
        deposits = list(lines.order_by("-date", "-id")[:4])
        if not deposits:
            if rec.average_of:
                rec.average_of = 0
                rec.save(update_fields=["average_of"])
            continue
        def part(line):
            paid = abs(line.amount)
            share = None if rec.category == "income" else bill_share(bill_rules, f"{line.title} {line.description}", paid)
            return paid if share is None else share

        average = (sum(part(d) for d in deposits) / len(deposits)).quantize(Decimal("0.01"))
        # Pay every week or two: the paydays count from the latest deposit.
        if rec.category == "income" and rec.frequency in ("weekly", "biweekly") and rec.anchor_date != deposits[0].date:
            rec.anchor_date = deposits[0].date
            rec.save(update_fields=["anchor_date", "updated_at"])
            changed = True
        if (rec.amount, rec.average_of, rec.original_currency) != (average, len(deposits), ""):
            rec.amount, rec.average_of = average, len(deposits)
            rec.original_amount, rec.original_currency = None, ""      # statements are in CAD
            rec.save(update_fields=["amount", "average_of", "original_amount", "original_currency", "updated_at"])
            changed = True
    return changed
