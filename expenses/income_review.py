"""
Income review: every deposit of a month, counted as income or left out (and why),
so the user can put right what isn't income. The counted ones add up to the income
shown everywhere else (assistant.advisor._month_figures).

"Not income" is the user's own answer (StatementTransaction.kind "not_income"):
nothing counts that deposit again by itself, even when it reads like pay or an ATM
deposit, or the statement is uploaded again.
"""
from decimal import Decimal

from django.db import transaction

from activity.context import activity_context

from .models import Income, StatementTransaction
from .review import GENERIC, _key

REASONS = ("own", "friend", "other")


def _month(ym):
    from assistant.advisor import _month_bounds
    return _month_bounds(ym)


def month_income(user, ym=None):
    from datetime import date
    from .income_policy import counts_as_income, deposit_class, income_words
    from .rules import is_shared, shared_matchers
    from .statement_breakdown import months
    from .statements_only import is_on
    available = months(user)
    ym = ym or (available[0] if available else f"{date.today():%Y-%m}")
    start, end = _month(ym)
    words, saved_only = income_words(user), is_on(user)
    roommates, friends = shared_matchers(user), shared_matchers(user, "friend")
    counted, left_out = [], []
    for t in (StatementTransaction.objects.filter(user=user, amount__gt=0, date__range=(start, end))
              .exclude(account__kind="credit_card").select_related("account", "income").order_by("date", "id")):
        title = t.income.title if t.income else t.title
        text = f"{title} {t.description}"
        row = {"id": t.id, "typed_in": False, "title": title, "description": t.description, "date": t.date.isoformat(),
               "amount": str(t.amount), "account": t.account.name,
               "category": (t.income.category if t.income else t.category) or "Other",
               "name": _key(title), "can_repeat": len(_key(title)) >= 3 and not GENERIC.match(_key(title)),
               "reviewed": t.reviewed}
        why, by_rule = "", False
        if roommates and is_shared(text, roommates):
            why, by_rule = "A roommate's share of the bills", True
        elif t.kind == "transfer":
            why = "Your own money moving"
        elif not counts_as_income(t.kind, text, words, saved_only):
            if friends and is_shared(text, friends):
                why, by_rule = "From a friend", True
            elif t.kind == "not_income":
                why = "From a friend" if t.category == "From friends" else "You marked it as not income"
            else:
                why = "A refund" if deposit_class(text, words) == "refund" else "Not counted"
        (left_out if why else counted).append({**row, "why": why, "by_rule": by_rule})
    linked = StatementTransaction.objects.filter(user=user, income__isnull=False).values("income_id")
    for i in Income.objects.filter(user=user, date__range=(start, end)).exclude(id__in=linked):
        if roommates and is_shared(f"{i.title} {i.notes}", roommates):
            continue
        counted.append({"id": i.id, "typed_in": True, "title": i.title, "description": "", "date": i.date.isoformat(),
                        "amount": str(i.amount), "account": "", "category": i.category, "name": i.title,
                        "can_repeat": False, "reviewed": True, "why": "", "by_rule": False})
    counted.sort(key=lambda r: r["date"])
    s = lambda rows: str(sum((Decimal(r["amount"]) for r in rows), Decimal("0.00")))
    return {"month": ym, "months": available, "counted": counted, "left_out": left_out,
            "total": s(counted), "left_out_total": s(left_out),
            "checked": bool(counted) and all(r["reviewed"] for r in counted)}


def _copies(tx):
    """This deposit and its copies on overlapping statements."""
    return StatementTransaction.objects.filter(user=tx.user, account=tx.account, date=tx.date, amount=tx.amount,
                                               description__iexact=tx.description)


def _drop_income(tx, kind, category=None):
    if tx.income_id:
        tx.income.delete()
        tx.income = None
    tx.kind, tx.reviewed = kind, True
    if category is not None:
        tx.category = category
    tx.save(update_fields=["income", "kind", "reviewed", "category"])


def _repeat(user, tx, reason):
    """The same answer for every deposit from that name. Returns the message."""
    from assistant.personal import add_rule
    name = _key(tx.title)
    rows = [t for t in StatementTransaction.objects.filter(user=user, amount__gt=0, title__icontains=name)
            .exclude(account__kind="credit_card").select_related("income") if _key(t.title).lower() == name.lower()]
    # A rule for own money also takes matching payments out of spending: only when there are none.
    spending = reason == "own" and StatementTransaction.objects.filter(
        user=user, amount__lt=0, title__icontains=name).exclude(kind__in=("transfer", "skipped")).exists()
    ruled = not spending and add_rule(user, name, treat_as="transfer" if reason == "own" else "friend").get("ok")
    for t in rows:
        t.refresh_from_db()
        _drop_income(t, "transfer" if reason == "own" else "not_income", "From friends" if reason == "friend" else None)
    n = f"{len(rows)} deposit{'s' if len(rows) != 1 else ''} from {name}"
    return (f"{n} left out, and future ones will be too." if ruled else
            f"{n} left out. You also have spending under that name, so check new deposits yourself.")


def resolve(user, action, row_id=None, reason="other", repeat=False, month=None):
    """action: not_income (reason own/friend/other, repeat = every deposit from that name),
    income, checked (the month looks right), remove_typed (an entry typed in)."""
    with transaction.atomic(), activity_context(source="app", reason="Income review"):
        if action == "checked":
            ids = [r["id"] for r in month_income(user, month)["counted"] if not r["typed_in"]]
            StatementTransaction.objects.filter(user=user, id__in=ids).update(reviewed=True)
            return {"ok": True, "message": "Month checked."}
        if not isinstance(row_id, int) or isinstance(row_id, bool):
            return {"ok": False, "message": "Pick a deposit."}
        if action == "remove_typed":
            linked = StatementTransaction.objects.filter(user=user, income__isnull=False).values("income_id")
            n, _ = Income.objects.filter(user=user, pk=row_id).exclude(id__in=linked).delete()
            return {"ok": bool(n), "message": "Entry deleted." if n else "Entry not found."}
        tx = (StatementTransaction.objects.filter(user=user, pk=row_id, amount__gt=0)
              .exclude(account__kind="credit_card").select_related("income", "statement", "account").first())
        if tx is None:
            return {"ok": False, "message": "Deposit not found."}
        if action == "not_income":
            if reason not in REASONS:
                return {"ok": False, "message": "reason must be own, friend or other."}
            if repeat and reason != "other" and len(_key(tx.title)) >= 3 and not GENERIC.match(_key(tx.title)):
                message = _repeat(user, tx, reason)
            else:
                for t in _copies(tx).select_related("income"):
                    _drop_income(t, "transfer" if reason == "own" else "not_income", "From friends" if reason == "friend" else None)
                message = f"{tx.title} isn't counted as income any more."
        elif action == "income":
            from .income_policy import income_category, income_words
            from .rules import is_shared, shared_matchers
            text = f"{tx.title} {tx.description}"
            if is_shared(text, shared_matchers(user)) or is_shared(text, shared_matchers(user, "friend")):
                return {"ok": False, "message": "One of your rules leaves this out. Delete that rule first, then count it."}
            if tx.income_id is None:
                category = income_category(text, income_words(user))
                tx.income = Income.objects.create(user=user, title=tx.title, amount=tx.amount, category=category, date=tx.date,
                                                  notes=f"Imported from {tx.statement.filename}")
                tx.category = category
            tx.kind, tx.reviewed = "income", True
            tx.save(update_fields=["income", "kind", "category", "reviewed"])
            message = f"{tx.title} counts as income."
        else:
            return {"ok": False, "message": "Unknown action."}
        # The usual pay is an average of the deposits: work it out again without (or with) this one.
        from financial_planner.services import refresh_average_pay, sync_current_month
        if refresh_average_pay(user):
            sync_current_month(user)
    return {"ok": True, "message": message}
