"""
"Did I pay extra?": per card this month, what the Planner planned, what was paid
(ticked payments, at the amount actually paid, plus extra payments made outside
the plan), the extra over the plan, and whether the payments show up on the bank
statements uploaded so far. Extra payments outside the plan are kept here, not
in the checklist, so the Planner's monthly refresh never touches them.
"""
import re
from datetime import date, timedelta
from decimal import Decimal

from django.conf import settings
from django.db import models, transaction

D0 = Decimal("0.00")
CARD_CATEGORIES = ("debt_min", "debt_extra")
INTEREST_RE = re.compile(r"\binterest|\bint charges?\b", re.I)


class ExtraPayment(models.Model):
    """Money paid on a debt outside the Planner's payments ("$100 extra on Scotia")."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="extra_payments")
    debt = models.ForeignKey("financial_planner.Debt", on_delete=models.CASCADE, related_name="extra_payments")
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    paid_on = models.DateField()
    note = models.CharField(max_length=200, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-paid_on", "-id"]


class StatementCheck(models.Model):
    """A new card statement against what the Planner expected the balance to be:
    the difference, and why (payments over the plan, spending and interest)."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="statement_checks")
    debt = models.ForeignKey("financial_planner.Debt", on_delete=models.CASCADE, related_name="statement_checks")
    card = models.CharField(max_length=120)
    period_start = models.DateField()
    period_end = models.DateField()
    expected = models.DecimalField(max_digits=12, decimal_places=2)       # last statement - planned payments + interest
    actual = models.DecimalField(max_digits=12, decimal_places=2)         # the statement's balance
    paid = models.DecimalField(max_digits=12, decimal_places=2)           # payments and credits on the statement
    planned = models.DecimalField(max_digits=12, decimal_places=2)        # the Planner's payments due in the period
    recorded_extra = models.DecimalField(max_digits=12, decimal_places=2, default=0)   # extras already noted
    spent = models.DecimalField(max_digits=12, decimal_places=2)          # purchases, fees and interest on it
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-period_end", "-id"]
        unique_together = [("debt", "period_end")]


def _money(v):
    return str(Decimal(v).quantize(Decimal("0.01")))


def record_extra(user, debt, amount, paid_on, note=""):
    """Paid extra on a debt: its balance comes down now (the next statement sets
    the exact figure). Returns the ExtraPayment."""
    from activity.context import activity_context
    amount = Decimal(str(amount)).quantize(Decimal("0.01"))
    if amount <= 0:
        raise ValueError("The amount must be more than 0.")
    with transaction.atomic(), activity_context(reason=f"Paid extra on {debt.name}"):
        debt.current_balance = max(D0, debt.current_balance - amount)
        if debt.current_balance == D0:
            debt.is_active = False
            debt.paid_off_date = paid_on
        debt.save()
        return ExtraPayment.objects.create(user=user, debt=debt, amount=amount, paid_on=paid_on, note=note[:200])


def undo_extra(user, pk):
    """Remove an extra payment and put its amount back on the debt."""
    from activity.context import activity_context
    extra = ExtraPayment.objects.select_related("debt").filter(user=user, pk=pk).first()
    if not extra:
        return False
    with transaction.atomic(), activity_context(reason=f"Removed extra payment on {extra.debt.name}"):
        debt = extra.debt
        debt.current_balance += extra.amount
        if not debt.is_active and debt.current_balance > 0:
            debt.is_active, debt.paid_off_date = True, None
        debt.save()
        extra.delete()
    return True


def _month_rows(user, year, month):
    """{debt_id: {"planned", "paid", "extra", "to_pay", "items": [...]}} for one month."""
    from .models import ChecklistItem
    first = date(year, month, 1)
    last = date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)
    rows = {}

    def row(debt_id):
        return rows.setdefault(debt_id, {"planned": D0, "paid": D0, "extra": D0, "to_pay": D0, "items": []})

    for item in ChecklistItem.objects.filter(monthly_plan__user=user, monthly_plan__year=year, monthly_plan__month=month,
                                             category__in=CARD_CATEGORIES, linked_debt__isnull=False):
        planned = item.amount or D0
        r = row(item.linked_debt_id)
        r["planned"] += planned
        if item.is_completed:
            paid = item.paid_amount if item.paid_amount is not None else planned
            r["paid"] += paid
            r["extra"] += paid - planned                    # paid more (or less) than planned when ticking
            r["items"].append({"label": item.label, "planned": _money(planned), "paid": _money(paid), "kind": "ticked"})
        else:
            r["to_pay"] += planned
    for x in ExtraPayment.objects.filter(user=user, paid_on__gte=first, paid_on__lte=last):
        r = row(x.debt_id)
        r["paid"] += x.amount
        r["extra"] += x.amount
        r["items"].append({"id": x.id, "label": x.note or "Extra payment", "paid": _money(x.amount),
                           "date": x.paid_on.isoformat(), "kind": "extra"})
    return rows


def _planned_between(user, debt, start, end):
    """The Planner's payments to this debt due from start to end (both included),
    and the extra already noted for them (paid over the plan when ticking, extras)."""
    from .models import ChecklistItem
    planned = noted = D0
    items = ChecklistItem.objects.filter(monthly_plan__user=user, linked_debt=debt, category__in=CARD_CATEGORIES,
                                         monthly_plan__year__gte=start.year, monthly_plan__year__lte=end.year)
    for item in items.select_related("monthly_plan"):
        y, m = item.monthly_plan.year, item.monthly_plan.month
        last = (date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)).day
        due = date(y, m, min(item.due_day or last, last))
        if start <= due <= end:
            planned += item.amount or D0
            if item.is_completed and item.paid_amount is not None and item.paid_amount > (item.amount or D0):
                noted += item.paid_amount - (item.amount or D0)
    for x in ExtraPayment.objects.filter(user=user, debt=debt, paid_on__gte=start, paid_on__lte=end):
        noted += x.amount
    return planned, noted


def _expected(debt, statement, planned, paid, spent):
    """What the Planner expects a statement to say: the last statement's balance, less the
    payments planned, plus a month's interest at the card's rate (as the Planner adds it;
    none when the plan paid the card off). {"last", "expected_interest", "expected", "actual"}"""
    actual = statement.new_balance
    last = statement.previous_balance if statement.previous_balance is not None else actual + paid - spent
    interest = (last * debt.monthly_interest_rate).quantize(Decimal("0.01")) if last > planned else D0
    return {"last": last, "expected_interest": interest, "expected": last - planned + interest, "actual": actual}


def check_statement(account, debt, statement):
    """Keep how a new statement compares with what the Planner expected of it. Returns
    the check as a dict (see check_brief), or None when they agree (within $1)."""
    paid = spent = D0
    for tx in statement.transactions.all():
        if tx.amount > 0:
            paid += tx.amount
        else:
            spent -= tx.amount
    planned, noted = _planned_between(account.user, debt, statement.period_start, statement.period_end)
    f = _expected(debt, statement, planned, paid, spent)
    if abs(f["expected"] - f["actual"]) < 1:
        return None
    row, _ = StatementCheck.objects.update_or_create(
        debt=debt, period_end=statement.period_end,
        defaults={"user": account.user, "card": account.name[:120], "period_start": statement.period_start,
                  "expected": f["expected"], "actual": f["actual"], "paid": paid, "planned": planned,
                  "recorded_extra": noted, "spent": spent})
    return check_brief(row)


def _from_statement(c):
    """The check worked out from its statement: what was expected (see _expected), what went
    on the card, split up, and how the balance moved since the statement before:
    {"purchases", "interest", "fees", "change"} (change > 0: it went up). The split is None
    when the statement is gone or its lines no longer add up to the check."""
    from expenses.income_policy import is_charge
    from expenses.models import Statement
    out = {"last": None, "expected_interest": None, "expected": c.expected, "actual": c.actual,
           "purchases": None, "interest": None, "fees": None, "change": c.spent - c.paid}
    st = (Statement.objects.filter(user=c.user_id, account__debt=c.debt_id, period_start=c.period_start, period_end=c.period_end)
          .order_by("-id").prefetch_related("transactions").first())
    if st is None or st.new_balance is None:
        return out
    out.update(_expected(c.debt, st, c.planned, c.paid, c.spent))
    out["change"] = out["actual"] - out["last"]
    split = {"purchases": D0, "interest": D0, "fees": D0}
    for tx in st.transactions.all():
        if tx.amount < 0:
            text = tx.description or tx.title                           # as the bank printed it
            kind = "purchases" if not is_charge(text) else "interest" if INTEREST_RE.search(text) else "fees"
            split[kind] -= tx.amount
    if sum(split.values(), D0) == c.spent:
        out.update(split)
    return out


def check_brief(c):
    """The check in plain words. extra_paid: paid over the Planner's payments;
    new_extra: the part of it not noted before (ticked over the plan, or extras)."""
    f = _from_statement(c)
    diff = f["expected"] - f["actual"]                        # > 0: lower than the Planner expected
    extra = max(c.paid - c.planned, D0)
    new_extra = max(extra - c.recorded_extra, D0)
    name = c.debt.name if c.debt_id else c.card
    if diff > 0:
        head = f"{name} came down ${diff:,.2f} more than the Planner expected."
    else:
        head = f"{name} is ${-diff:,.2f} higher than the Planner expected."
    why = []
    if extra >= 1:
        why.append(f"you paid ${c.paid:,.2f} on this statement, ${extra:,.2f} more than the Planner's ${c.planned:,.2f}")
    elif c.planned - c.paid >= 1:
        why.append(f"you paid ${c.paid:,.2f} on this statement, ${c.planned - c.paid:,.2f} less than the Planner's ${c.planned:,.2f}")
    if c.spent >= 1:
        parts = [f"${f[k]:,.2f} of {k}" for k in ("purchases", "interest", "fees") if f[k]]
        parts = ", ".join(parts[:-1]) + " and " + parts[-1] if len(parts) > 1 else "".join(parts)
        why.append(f"{parts or f'${c.spent:,.2f} of spending, fees and interest'} went on it")
    why = "; ".join(why)
    text = head + (f" {why[:1].upper()}{why[1:]}." if why else "")
    change = f["change"]
    if abs(change) >= 1:
        text += f" Since the last statement the card went {'up' if change > 0 else 'down'} ${abs(change):,.2f}."
    return {"id": c.id, "debt_id": c.debt_id, "name": name, "card": c.card,
            "period_start": c.period_start.isoformat(), "period_end": c.period_end.isoformat(),
            "difference": _money(diff),
            "lower": diff > 0, "paid": _money(c.paid), "planned": _money(c.planned), "spent": _money(c.spent),
            **{k: _money(v) if v is not None else None for k, v in f.items()},
            "extra_paid": _money(extra), "new_extra": _money(new_extra), "text": text}


def recent_checks(user, today, days=62):
    """Each card's newest statement check from the last couple of months."""
    seen, out = set(), []
    for c in StatementCheck.objects.filter(user=user, period_end__gte=today - timedelta(days=days)).select_related("debt"):
        if c.debt_id not in seen:
            seen.add(c.debt_id)
            brief = check_brief(c)
            if abs(Decimal(brief["difference"])) >= 1:
                out.append(brief)
    return out


def _on_statements(user, debt, first, last):
    """Payments to this card from the bank statements uploaded, dated this month,
    and how far those statements go. (total or None, covered_to or None)"""
    from expenses.card_debts import payments_since
    from expenses.models import Account, Statement
    accounts = list(Account.objects.filter(user=user, debt=debt))
    if not accounts:
        return None, None
    found = {}
    for acc in accounts:
        for t in payments_since(acc, first - timedelta(days=1)):
            if t.date <= last:
                found[t.id] = -t.amount
    covered = (Statement.objects.filter(account__user=user).exclude(account__kind="credit_card")
               .order_by("-period_end").values_list("period_end", flat=True).first())
    return sum(found.values(), D0), covered


def extra_summary(user, today):
    """This month card by card, and the extra paid this year."""
    from .models import Debt
    first = date(today.year, today.month, 1)
    last = date(today.year + (today.month == 12), today.month % 12 + 1, 1) - timedelta(days=1)
    rows = _month_rows(user, today.year, today.month)
    cards = {d.id: d for d in Debt.objects.filter(user=user).filter(models.Q(is_active=True) | models.Q(id__in=list(rows)))}
    out = []
    for debt_id, r in rows.items():
        debt = cards.get(debt_id)
        if not debt:
            continue
        found, covered = _on_statements(user, debt, first, last)
        if found is None:
            check = None
        elif abs(found - r["paid"]) < 1:
            check = "matches"
        elif covered and covered >= min(today, last) - timedelta(days=3):
            check = "differs"                         # statements cover the month: something doesn't add up
        else:
            check = "waiting"                         # statements don't reach this far yet
        out.append({"debt_id": debt_id, "name": debt.name, "is_card": debt.debt_type == "credit_card",
                    "planned": _money(r["planned"]), "paid": _money(r["paid"]), "extra": _money(r["extra"]),
                    "still_to_pay": _money(r["to_pay"]), "items": r["items"],
                    "on_statements": _money(found) if found is not None else None,
                    "statements_to": covered.isoformat() if covered else None, "check": check})
    out.sort(key=lambda r: (not r["is_card"], r["name"]))
    found = {}
    for c in StatementCheck.objects.filter(user=user, period_end__year=today.year):
        b = check_brief(c)
        found[c.period_end.month] = found.get(c.period_end.month, D0) + Decimal(b["new_extra"])
    year = []
    for m in range(1, today.month + 1):
        extra = sum((r["extra"] for r in _month_rows(user, today.year, m).values()), D0) + found.get(m, D0)
        year.append({"month": f"{today.year}-{m:02d}", "extra": _money(extra),
                     "from_statements": _money(found.get(m, D0))})
    return {"month": f"{today.year}-{today.month:02d}", "debts": out,
            "planned": _money(sum((Decimal(r["planned"]) for r in out), D0)),
            "paid": _money(sum((Decimal(r["paid"]) for r in out), D0)),
            "extra": _money(sum((Decimal(r["extra"]) for r in out), D0)),
            "still_to_pay": _money(sum((Decimal(r["still_to_pay"]) for r in out), D0)),
            "statements": recent_checks(user, today),
            "this_year": {"extra": _money(sum((Decimal(y["extra"]) for y in year), D0)), "by_month": year}}
