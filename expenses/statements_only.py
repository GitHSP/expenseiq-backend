"""
Following the statements only.

The switch: every expense the user (or Aurora) typed in is removed, and the
statement rows that were skipped as "Already recorded" because of one of
those typed entries become the expense instead (keeping the category the
user picked). Expenses imported from statements stay as they are.

Income works the same way: income typed in is removed, and every deposit on
a bank account becomes income, except own transfers, refunds, roommates'
shares of the bills and money from friends (a "friend" rule).

After the switch, anything typed in is `pending`: it counts right away, and
when a statement with the same charge (same amount, a few days apart) is
uploaded, the statement row replaces it. An entry marked as not on a
statement (cash, spending abroad) is never pending.
"""
from decimal import Decimal

from django.db import transaction
from django.db.models import Sum

from activity.context import activity_context, log_activity

from .models import Expense, Income, StatementsOnly, StatementTransaction

MATCH_DAYS = 5          # a card charge can post a few days after the purchase
IMPORTED = "Imported from"


def is_on(user):
    return StatementsOnly.objects.filter(user=user).exists()


def typed_in(user):
    """Expenses that didn't come from a statement."""
    linked = StatementTransaction.objects.filter(user=user, expense__isnull=False).values("expense_id")
    return Expense.objects.filter(user=user).exclude(id__in=linked).exclude(notes__startswith=IMPORTED)


def typed_in_income(user):
    """Income that didn't come from a statement."""
    linked = StatementTransaction.objects.filter(user=user, income__isnull=False).values("income_id")
    return Income.objects.filter(user=user).exclude(id__in=linked).exclude(notes__startswith=IMPORTED)


def _deposits(user, manual_income, replace=True, kinds=("skipped", "duplicate"), strict=False):
    """Deposits on bank accounts that become income: [(row, category)].
    A row skipped as "already recorded" counts unless the same deposit is
    already income (a copy from an overlapping statement), even when the entry
    it matched has since been deleted. replace: a typed-in entry for the same
    deposit is being removed, so the row takes its place (and its category);
    otherwise the typed-in entry stays and the row is left out. strict: only
    pay, benefits and ATM deposits (not every deposit)."""
    from .income_policy import deposit_class, income_category, income_words, is_charge
    from .rules import is_shared, shared_matchers
    words = income_words(user)
    not_income = shared_matchers(user) + shared_matchers(user, "friend")
    rows = (StatementTransaction.objects.filter(user=user, amount__gt=0, income__isnull=True,
                                                kind__in=kinds)
            .exclude(account__kind="credit_card").order_by("date", "id"))
    counted = {}                              # (account, amount) -> dates already income
    for t in StatementTransaction.objects.filter(user=user, amount__gt=0, kind="income").exclude(account__kind="credit_card"):
        counted.setdefault((t.account_id, t.amount), []).append(t.date)

    def already(tx):
        return any(abs((d - tx.date).days) <= 3 for d in counted.get((tx.account_id, tx.amount), []))
    by_amount = {}
    for i in manual_income:
        by_amount.setdefault(i.amount, []).append(i)
    used, out = set(), []
    for tx in rows:
        text = f"{tx.title} {tx.description}"
        if already(tx) or is_shared(text, not_income) or deposit_class(text, words, not strict) != "income":
            continue
        typed = _closest(by_amount.get(tx.amount, []), tx.amount, tx.date, used)
        if typed:
            used.add(typed.id)
            if not replace:
                continue                      # typed in, and it stays: already counted
        if is_charge(text) and "interest" not in text.lower():
            continue                          # a fee coming back
        counted.setdefault((tx.account_id, tx.amount), []).append(tx.date)
        out.append((tx, typed.category if typed else income_category(text, words)))
    return out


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
            .exclude(account__kind="credit_card")          # card purchases count when the card is paid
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
    typed_income = list(typed_in_income(user))
    # Before the switch: what it would do. After: deposits not counted yet (the button).
    deposits = _deposits(user, typed_income, replace=not is_on(user))
    return {
        "income_typed_in": len(typed_income),
        "income_typed_in_total": str(sum((i.amount for i in typed_income), Decimal("0"))),
        "deposits_to_income": len(deposits),
        "deposits_to_income_total": str(sum((tx.amount for tx, _ in deposits), Decimal("0"))),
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
    with transaction.atomic(), activity_context(source="app", quiet={"expense", "income"}):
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
        # Income: every deposit counts (except refunds, own transfers, roommates, friends).
        typed_income = list(typed_in_income(user))
        deposits = _deposits(user, typed_income)
        for tx, category in deposits:
            tx.income = Income.objects.create(user=user, title=tx.title, amount=tx.amount, category=category,
                                              date=tx.date, notes=f"{IMPORTED} {tx.statement.filename}")
            tx.kind, tx.category = "income", category
            tx.save(update_fields=["income", "kind", "category"])
        income_removed = Income.objects.filter(id__in=[i.id for i in typed_income])
        income_total = income_removed.aggregate(s=Sum("amount"))["s"] or Decimal("0")
        income_count = income_removed.count()
        income_removed.delete()
        StatementsOnly.objects.get_or_create(user=user)
    added = sum((-tx.amount for tx, _ in pairs), Decimal("0"))
    log_activity(
        user, "expense", "deleted", f"Switched to statements only: {count} typed-in expenses removed",
        changes=[{"field": "amount", "label": "Removed", "before": str(total), "after": None, "money": True}],
        details={"removed": count, "removed_total": str(total), "from_statements": len(pairs),
                 "from_statements_total": str(added), "income_removed": income_count,
                 "income_removed_total": str(income_total), "deposits_to_income": len(deposits)},
        source="app", reason="Expenses now follow the uploaded statements",
    )
    deposit_total = sum((tx.amount for tx, _ in deposits), Decimal("0"))
    if income_count or deposits:
        log_activity(
            user, "income", "deleted", f"Switched to statements only: {income_count} typed-in income entries removed",
            changes=[{"field": "amount", "label": "Removed", "before": str(income_total), "after": None, "money": True}],
            details={"removed": income_count, "removed_total": str(income_total),
                     "deposits_to_income": len(deposits), "deposits_to_income_total": str(deposit_total)},
            source="app", reason="Income now follows the deposits on the uploaded statements",
        )
    return {"removed": count, "removed_total": str(total),
            "from_statements": len(pairs), "from_statements_total": str(added),
            "income_removed": income_count, "income_removed_total": str(income_total),
            "deposits_to_income": len(deposits), "deposits_to_income_total": str(deposit_total)}


def convert_deposits(user, kinds=("skipped", "duplicate"), strict=False):
    """With statements only on: deposits that aren't counted yet become income
    (after an upload, or when the user asks). strict: only pay, benefits and
    ATM deposits. Returns (count, total)."""
    deposits = _deposits(user, list(typed_in_income(user)), replace=False, kinds=kinds, strict=strict)
    if not deposits:
        return 0, Decimal("0")
    with transaction.atomic(), activity_context(source="app", quiet={"income"}):
        for tx, category in deposits:
            tx.income = Income.objects.create(user=user, title=tx.title, amount=tx.amount, category=category,
                                              date=tx.date, notes=f"{IMPORTED} {tx.statement.filename}")
            tx.kind, tx.category = "income", category
            tx.save(update_fields=["income", "kind", "category"])
    total = sum((tx.amount for tx, _ in deposits), Decimal("0"))
    log_activity(user, "income", "created", f"{len(deposits)} bank deposits counted as income",
                 details={"count": len(deposits), "total": str(total)}, source="app",
                 reason="Statements only: every bank deposit is income")
    return len(deposits), total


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


def pay_as_salary(user):
    """Income saved from a statement as "Other" that is pay from an employer
    ("WIDGET CO LTD", "PAYROLL") becomes Salary. Returns how many changed."""
    from .income_policy import income_category, income_words
    words = income_words(user)
    changed = 0
    for tx in (StatementTransaction.objects.filter(user=user, kind="income", income__category="Other")
               .select_related("income")):
        if income_category(f"{tx.title} {tx.description}", words) == "Salary":
            tx.income.category = "Salary"
            tx.income.save(update_fields=["category"])
            tx.category = "Salary"
            tx.save(update_fields=["category"])
            changed += 1
    return changed


def tidy_income(user):
    """After an upload (and once on deploy), with statements only on: deposits
    already recorded whose entry is gone, and pay/benefits/ATM deposits left
    unticked, count as income; employer pay is filed as Salary."""
    if not is_on(user):
        return 0, Decimal("0"), 0
    n1, t1 = convert_deposits(user, kinds=("duplicate",))
    n2, t2 = convert_deposits(user, kinds=("skipped",), strict=True)
    return n1 + n2, t1 + t2, pay_as_salary(user)
