"""
Following the statements only.

The switch: every expense the user (or Aurora) typed in is removed, and the
statement rows that were skipped as "Already recorded" because of one of
those typed entries become the expense instead (keeping the category the
user picked). Expenses imported from statements stay as they are.

After the switch, anything typed in is `pending`: it counts right away, and
when a statement with the same charge (same amount, a few days apart) is
uploaded, the statement row replaces it. An entry marked as not on a
statement (cash, spending abroad) is never pending.
"""
from decimal import Decimal

from django.db import transaction
from django.db.models import Sum

from activity.context import activity_context, log_activity

from .models import Expense, StatementsOnly, StatementTransaction

MATCH_DAYS = 5          # a card charge can post a few days after the purchase
IMPORTED = "Imported from"


def is_on(user):
    return StatementsOnly.objects.filter(user=user).exists()


def typed_in(user):
    """Expenses that didn't come from a statement."""
    linked = StatementTransaction.objects.filter(user=user, expense__isnull=False).values("expense_id")
    return Expense.objects.filter(user=user).exclude(id__in=linked).exclude(notes__startswith=IMPORTED)


def _closest(candidates, amount, day, used):
    best = None
    for c in candidates:
        if c.id in used or c.amount != amount:
            continue
        gap = abs((c.date - day).days)
        if gap <= MATCH_DAYS and (best is None or gap < best[0]):
            best = (gap, c)
    return best[1] if best else None


def _matches(user, manual):
    """Statement rows marked "Already recorded" that one of the typed-in
    expenses was standing in for: [(row, expense)]. Each expense stands in for
    one row at most, so a row that's only a copy from an overlapping statement
    isn't turned into a second expense."""
    rows = (StatementTransaction.objects.filter(user=user, kind="duplicate", amount__lt=0, expense__isnull=True)
            .select_related("statement").order_by("date", "id"))
    by_amount = {}
    for e in manual:
        by_amount.setdefault(e.amount, []).append(e)
    used, pairs, seen = set(), [], set()
    for tx in rows:
        key = (tx.date, tx.amount, tx.description.lower())
        if key in seen:                       # the same charge on two overlapping statements
            continue
        e = _closest(by_amount.get(-tx.amount, []), -tx.amount, tx.date, used)
        if e:
            used.add(e.id)
            seen.add(key)
            pairs.append((tx, e))
    return pairs


def preview(user):
    manual = list(typed_in(user).order_by("date"))
    pairs = _matches(user, manual)
    total = sum((e.amount for e in manual), Decimal("0"))
    return {
        "on": is_on(user),
        "since": StatementsOnly.objects.filter(user=user).values_list("since", flat=True).first(),
        "typed_in": len(manual),
        "typed_in_total": str(total),
        "first_date": manual[0].date.isoformat() if manual else None,
        "last_date": manual[-1].date.isoformat() if manual else None,
        "from_statements": len(pairs),
        "from_statements_total": str(sum((-tx.amount for tx, _ in pairs), Decimal("0"))),
        "not_on_a_statement": len(manual) - len(pairs),
        "pending": Expense.objects.filter(user=user, pending=True).count(),
    }


def switch_on(user):
    """Remove the typed-in expenses, turn the statement rows they stood in for
    into expenses, and mark new typed-in expenses temporary from now on."""
    manual = list(typed_in(user))
    pairs = _matches(user, manual)
    with transaction.atomic(), activity_context(source="app", quiet={"expense"}):
        for tx, e in pairs:
            tx.expense = Expense.objects.create(
                user=user, title=tx.title, amount=-tx.amount, category=e.category or tx.category or "Other",
                date=tx.date, notes=f"{IMPORTED} {tx.statement.filename}")
            tx.kind, tx.category = "expense", tx.expense.category
            tx.save(update_fields=["expense", "kind", "category"])
        removed = Expense.objects.filter(id__in=[e.id for e in manual])
        total = removed.aggregate(s=Sum("amount"))["s"] or Decimal("0")
        count = removed.count()
        removed.delete()
        StatementsOnly.objects.get_or_create(user=user)
    added = sum((-tx.amount for tx, _ in pairs), Decimal("0"))
    log_activity(
        user, "expense", "deleted", f"Switched to statements only: {count} typed-in expenses removed",
        changes=[{"field": "amount", "label": "Removed", "before": str(total), "after": None, "money": True}],
        details={"removed": count, "removed_total": str(total), "from_statements": len(pairs),
                 "from_statements_total": str(added)},
        source="app", reason="Expenses now follow the uploaded statements",
    )
    return {"removed": count, "removed_total": str(total),
            "from_statements": len(pairs), "from_statements_total": str(added)}


def switch_off(user):
    """Typed-in expenses count for good again; nothing is deleted."""
    with transaction.atomic():
        StatementsOnly.objects.filter(user=user).delete()
        kept = Expense.objects.filter(user=user, pending=True).update(pending=False)
    return {"kept": kept}


def replace_pending(user, expenses):
    """Each expense just imported from a statement takes the place of the
    temporary one typed in for the same charge (same amount, a few days apart),
    keeping the category the user picked. Returns how many were replaced."""
    pending = list(Expense.objects.filter(user=user, pending=True))
    if not pending or not expenses:
        return 0
    used, gone = set(), []
    for imported in expenses:
        if not isinstance(imported, Expense):
            continue
        p = _closest(pending, imported.amount, imported.date, used)
        if not p:
            continue
        used.add(p.id)
        gone.append(p.id)
        if p.category and p.category != "Other" and p.category != imported.category:
            imported.category = p.category
            imported.save(update_fields=["category"])
            StatementTransaction.objects.filter(expense=imported).update(category=p.category)
    if gone:
        with activity_context(quiet={"expense"}):
            Expense.objects.filter(id__in=gone).delete()
    return len(gone)
