"""
Where the cards will likely end this month and next, usual spending included.
The Planner's own figures (payments and interest) leave new spending out, so a
month can be paid in full and still end over its usage target. This adds what
usually goes on each card, by its last statements, and warns when that goes
over the target. An estimate to look at: it never changes a payment.
"""
from calendar import monthrange
from datetime import datetime, time, timedelta
from decimal import ROUND_UP, Decimal

from django.utils import timezone

D0 = Decimal("0.00")
STATEMENTS = 3               # each card's newest statements the usual spending comes from
STATEMENTS_WITHIN = 125      # days; older ones don't say what's usual now
MAX_GAP = 45                 # days since the last statement counted as not yet in the balance
MONTH_DAYS = Decimal("30.4")


def _money(v):
    return str(Decimal(v).quantize(Decimal("0.01")))


def _per_day(debt, today):
    """(usual spending a day, end of the newest statement) from the card's last
    statements: purchases and fees less refunds. Interest isn't counted (the Planner
    adds it itself), nor payments and transfers. None without a recent statement."""
    from expenses.income_policy import is_charge
    from expenses.models import Statement
    rows = list(Statement.objects.filter(account__debt=debt, account__kind="credit_card", period_start__isnull=False,
                                         period_end__isnull=False, period_end__lte=today,
                                         period_end__gte=today - timedelta(days=STATEMENTS_WITHIN))
                .order_by("-period_end").prefetch_related("transactions")[:STATEMENTS])
    if not rows:
        return None
    days, total, seen = set(), D0, set()
    for st in rows:
        days.update(st.period_start + timedelta(days=i) for i in range((st.period_end - st.period_start).days + 1))
        here = set()
        for t in st.transactions.all():
            text = f"{t.title} {t.description}".lower()
            key = (t.account_id, t.date, t.amount, t.description.lower())
            if key in seen:
                continue                               # the same line on an overlapping statement
            here.add(key)                              # (twice on one statement: two purchases)
            if t.kind == "transfer" or (t.amount > 0 and "payment" in text):
                continue
            if "interest" in text and is_charge(text):
                continue
            total -= t.amount
        seen |= here
    return max(total, D0) / len(days), rows[0].period_end


def _not_in_balance_since(user, debt, statement_end, today):
    """The day after which purchases aren't in the balance: the last statement's end,
    or the day the balance was typed in since."""
    from activity.models import ActivityLog
    since = statement_end
    start = timezone.make_aware(datetime.combine(statement_end + timedelta(days=1), time.min))
    for log in ActivityLog.objects.filter(user=user, area="debt", object_id=debt.id, action="updated",
                                          source__in=("app", "assistant"), created_at__gte=start).order_by("-created_at"):
        if not log.reason and any(c.get("field") == "current_balance" for c in (log.changes or [])):
            since = timezone.localtime(log.created_at).date()
            break
    return min(max(since, today - timedelta(days=MAX_GAP)), today)


def usual_spending(user, cards, today):
    """{debt_id: {"name", "per_day", "since"}}, and the names of cards without a recent statement."""
    out, unknown = {}, []
    for c in cards:
        hit = _per_day(c, today)
        if hit is None:
            unknown.append(c.name)
            continue
        out[c.id] = {"name": c.name, "per_day": hit[0], "since": _not_in_balance_since(user, c, hit[1], today)}
    return out, unknown


def expected_end(spending, unknown, balance, limit, target, year, month):
    """The cards' likely balance and usage at the end of a month: `balance` (after the
    Planner's payments) plus the usual spending from now to then. None with no statements."""
    if not spending or not limit:
        return None
    from datetime import date
    end = date(year, month, monthrange(year, month)[1])
    cards = [{"name": s["name"], "a_month": _money(s["per_day"] * MONTH_DAYS),
              "new_spending": s["per_day"] * max((end - s["since"]).days, 0)} for s in spending.values()]
    new = sum((c["new_spending"] for c in cards), D0)
    total = balance + new
    over = total - limit * target / 100 if target is not None else D0
    return {"month": f"{year}-{month:02d}", "target": target,
            "planned_usage": float(round(balance / limit * 100, 1)),
            "new_spending": _money(new), "a_month": _money(sum((s["per_day"] * MONTH_DAYS for s in spending.values()), D0)),
            "balance": _money(total), "usage": float(round(total / limit * 100, 1)),
            "over_target": over >= 1, "over_by": str(max(over, D0).quantize(Decimal("1"), rounding=ROUND_UP)) if over >= 1 else "0",
            "cards": [{**c, "new_spending": _money(c["new_spending"])} for c in cards], "no_statements": unknown}


def card_forecast(user, today=None, nxt=None):
    """This month and next with usual spending: {"this_month", "next_month", "warnings": [...]}.
    `nxt`: next month's preview, when the caller has it already."""
    from .models import Debt
    from .services import preview_next_month, still_to_come_off
    from .usage_plan import target_for
    today = today or timezone.localdate()
    cards = [c for c in Debt.objects.filter(user=user, debt_type="credit_card", is_active=True) if c.credit_limit]
    if not cards:
        return {"this_month": None, "next_month": None, "warnings": []}
    limit = sum((c.credit_limit for c in cards), D0)
    pending = still_to_come_off(user, today)
    balance = sum((max(c.current_balance - sum((a for _, a, _ in pending.get(c.id, [])), D0), D0) for c in cards), D0)
    spending, unknown = usual_spending(user, cards, today)
    this = expected_end(spending, unknown, balance, limit, target_for(user, today.replace(day=1)), today.year, today.month)
    nxt = nxt or preview_next_month(user, today)
    then = (nxt.get("card_usage") or {}).get("expected")
    return {"this_month": this, "next_month": then, "warnings": [m for m in (this, then) if m and m["over_target"]]}
