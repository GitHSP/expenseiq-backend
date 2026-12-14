"""
Planner payments ticked this month that no bank statement shows yet.

The Dashboard's "Left this month" counts what has left the bank as spending, and that
only arrives with the chequing statement, usually after the month ends. Until then,
the payments ticked in the Planner are the best record of it: one ticked after the
newest chequing statement's last day is taken off as well. Once a statement covering
that day is uploaded, its real bank rows count instead, so nothing is counted twice.

Left out: income, payments made on a card (the card payment from the bank counts),
and savings (own money moving, which statements don't count as spending either).
"""
from decimal import Decimal

from django.db.models import Max
from django.utils import timezone

SKIP = ("income", "savings")


def statements_through(user):
    """The last day the uploaded chequing statements cover, or None."""
    from expenses.models import Statement
    return (Statement.objects.filter(user=user, account__kind="chequing", account__closed=False)
            .aggregate(last=Max("period_end"))["last"])


def ticked_not_on_statement(user, today):
    """{"total", "through", "items": [{label, amount, date}]} for this month."""
    from .models import ChecklistItem
    through = statements_through(user)
    items = (ChecklistItem.objects
             .filter(monthly_plan__user=user, monthly_plan__year=today.year, monthly_plan__month=today.month,
                     is_completed=True)
             .exclude(category__in=SKIP)
             .select_related("recurring_item").order_by("completed_at", "id"))
    total, rows = Decimal("0.00"), []
    for it in items:
        if it.recurring_item_id and it.recurring_item.paid_by_card:
            continue
        amount = it.paid_amount if it.paid_amount is not None else it.amount
        if not amount or amount <= 0:
            continue
        day = timezone.localtime(it.completed_at).date() if it.completed_at else today
        if through is not None and day <= through:
            continue                                   # the statement already has it
        total += amount
        rows.append({"label": it.label, "amount": f"{amount:.2f}", "date": day.isoformat()})
    return {"total": f"{total:.2f}", "through": through.isoformat() if through else None, "items": rows}
