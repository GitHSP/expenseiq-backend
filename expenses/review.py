"""
Review: one place to tidy what came in from the statements, across every month.

  duplicates   expenses (or income) that look entered twice: same amount, a few
               days apart, one typed in and one from a statement, or the same
               thing twice the same day. The statement's copy is kept.
  not_counted  statement rows marked "Already recorded" whose entry isn't there
               any more (deleted later), so that money isn't counted anywhere.
  to_review    grouped by merchant, so one answer covers every month:
                 uncategorized - expenses from statements left as "Other"
                 not_saved     money going out of a bank account that wasn't
                               saved as anything (not a transfer between your
                               own accounts or a card payment)
Answers: pick a category (a rule: every past and future row from that
merchant gets it), count it as spending, it's not spending (own money), or
leave it as it is (reviewed: it doesn't come back).
"""
import re
from datetime import timedelta
from decimal import Decimal

from django.db import transaction

from .models import Expense, Income, MerchantRule, ReviewDismissed, StatementTransaction

DUP_DAYS = 3
NOT_COUNTED_DAYS = 5
UNSORTED = ("", "Other", "Uncategorized", "Uncategorised")
# Bank wording, not a merchant: many different shops share it, so no rule is made from it.
GENERIC = re.compile(r"^(intl|international|visa|debit|pos|point of|purchase|interac|e-?transfer|payment|"
                     r"withdrawal|service charge|fee|misc|retail|bill payment|online)\b", re.I)


def _key(title):
    """A merchant's name without store numbers, dates and the city: 'TIM HORTONS #1234 TORONTO ON'
    -> 'TIM HORTONS'. Used to group rows and as the rule's match text, so it stays a piece of the
    original text (rules match on 'contains')."""
    t = re.sub(r"[#*]\s*\w*\d\w*|\b\d[\d\-/]*\b", " ", title or "")
    words = re.sub(r"\s+", " ", t).strip().split(" ")
    if not words or not words[0]:
        return (title or "").strip()[:60]
    first = words[0]
    if len(first) >= 10 or "*" in first or "." in first:      # 'Upg*Paymentico.Com', 'Myzenbase.Com'
        return first[:60]
    key = " ".join(words[:2])
    return (" ".join(words[:3]) if len(key) < 6 else key)[:60]


def _dup_key(field, ids):
    return f"{field}:{','.join(str(i) for i in sorted(ids))}"


def duplicates(user):
    dismissed = set(ReviewDismissed.objects.filter(user=user).values_list("key", flat=True))
    out = []
    for model, field in ((Expense, "expense"), (Income, "income")):
        imported = set(StatementTransaction.objects.filter(user=user, **{f"{field}__isnull": False})
                       .values_list(f"{field}_id", flat=True))
        rows = list(model.objects.filter(user=user).order_by("amount", "date", "id"))
        used = set()
        for i, a in enumerate(rows):
            if a.id in used:
                continue
            group = [a]
            for b in rows[i + 1:]:
                if b.amount != a.amount:
                    break
                if b.id in used or abs((b.date - a.date).days) > DUP_DAYS:
                    continue
                a_imp, b_imp = a.id in imported, b.id in imported
                same_day_same_name = b.date == a.date and _key(b.title).lower() == _key(a.title).lower()
                if a_imp != b_imp or (same_day_same_name and not (a_imp and b_imp)):
                    group.append(b)
            if len(group) < 2 or _dup_key(field, [g.id for g in group]) in dismissed:
                continue
            used |= {g.id for g in group}
            keep = next((g for g in group if g.id in imported), group[0])
            sure = any(g.id in imported for g in group) and any(g.id not in imported for g in group)
            out.append({
                "kind": field, "key": _dup_key(field, [g.id for g in group]), "amount": str(a.amount), "keep": keep.id, "remove": [g.id for g in group if g is not keep],
                "sure": sure,
                "why": ("Typed in and also on a statement" if sure else "Entered twice the same day"),
                "entries": [{"id": g.id, "title": g.title, "date": g.date.isoformat(), "category": g.category,
                             "from_statement": g.id in imported} for g in group]})
    return out


def not_counted(user):
    """Money out that isn't counted: 'Already recorded' rows whose entry is gone, and
    shop purchases an older import took for a transfer (why = "purchase")."""
    return _entry_gone(user) + _purchases_as_transfers(user)


def _purchases_as_transfers(user):
    from .statement_import import STORE_PURCHASE
    own = [m.lower() for m in MerchantRule.objects.filter(user=user, treat_as="transfer").values_list("match", flat=True)]
    seen, out = set(), []
    for t in (StatementTransaction.objects.filter(user=user, kind="transfer", amount__lt=0, expense__isnull=True, reviewed=False,
                                                  description__icontains="purchase")
              .exclude(account__kind="credit_card").select_related("account").order_by("date")):
        text = f"{t.title} {t.description}".lower()
        k = (t.date, t.amount, t.description.lower())
        if k in seen or not STORE_PURCHASE.search(t.description) or any(m in text for m in own):
            continue                                 # listed already, or the user's own rule says it's their money moving
        seen.add(k)
        out.append({"id": t.id, "title": t.title, "date": t.date.isoformat(), "amount": str(-t.amount),
                    "account": t.account.name, "category": t.category or "Other", "why": "purchase"})
    return out


def _entry_gone(user):
    rows = list(StatementTransaction.objects.filter(user=user, kind="duplicate", amount__lt=0, expense__isnull=True,
                                                    reviewed=False)
                .exclude(account__kind="credit_card").select_related("account").order_by("date"))
    if not rows:
        return []
    lo, hi = rows[0].date - timedelta(days=NOT_COUNTED_DAYS), rows[-1].date + timedelta(days=NOT_COUNTED_DAYS)
    have = {}
    for amount, d in Expense.objects.filter(user=user, date__range=(lo, hi)).values_list("amount", "date"):
        have.setdefault(amount, []).append(d)
    seen, out = set(), []
    for t in rows:
        k = (t.date, t.amount, t.description.lower())
        if k in seen:                                # the same charge on two overlapping statements
            continue
        seen.add(k)
        if any(abs((d - t.date).days) <= NOT_COUNTED_DAYS for d in have.get(-t.amount, [])):
            continue
        out.append({"id": t.id, "title": t.title, "date": t.date.isoformat(), "amount": str(-t.amount),
                    "account": t.account.name, "category": t.category or "Other", "why": "entry_gone"})
    return out


def to_review(user):
    groups = {}

    def add(kind, t, entry=None):
        name = _key(t.title)
        g = groups.setdefault((kind, name.lower()), {
            "kind": kind, "merchant": name, "count": 0, "total": Decimal("0"), "ids": [],
            "first": t.date, "last": t.date, "accounts": set(), "sample": t.description[:80], "rows": [],
            "generic": bool(GENERIC.match(name))})
        g["count"] += 1
        g["total"] += -t.amount
        g["ids"].append(t.id)
        g["rows"].append({"id": t.id, "date": t.date.isoformat(), "amount": str(-t.amount), "text": t.description,
                          "account": t.account.name})
        g["first"], g["last"] = min(g["first"], t.date), max(g["last"], t.date)
        g["accounts"].add(t.account.name)

    for t in (StatementTransaction.objects.filter(user=user, kind="expense", reviewed=False, expense__isnull=False,
                                                  expense__category__in=UNSORTED)
              .select_related("account")):
        add("uncategorized", t)
    for t in (StatementTransaction.objects.filter(user=user, kind="skipped", amount__lt=0, reviewed=False,
                                                  expense__isnull=True)
              .exclude(account__kind="credit_card").select_related("account")):
        add("not_saved", t)
    out = []
    for g in groups.values():
        g["rows"].sort(key=lambda r: r["date"], reverse=True)
        out.append({**g, "total": str(g["total"]), "first": g["first"].isoformat(), "last": g["last"].isoformat(),
                    "accounts": sorted(g["accounts"])})
    return sorted(out, key=lambda g: (-Decimal(g["total"]), g["merchant"]))


def _with_rows(user, items):
    """The expenses behind each merchant Aurora flagged, newest first."""
    ids = {i for item in items for i in item["ids"]}
    found = {e.id: e for e in Expense.objects.filter(user=user, id__in=ids).only("id", "date", "amount", "title")} if ids else {}
    return [{**item, "rows": sorted(({"id": e.id, "date": e.date.isoformat(), "amount": str(e.amount), "text": e.title, "account": ""}
                                     for e in (found.get(i) for i in item["ids"]) if e), key=lambda r: r["date"], reverse=True)}
            for item in items]


def analyse(user):
    from .statements_only import is_on, preview
    dups = duplicates(user)
    missing = not_counted(user)
    from .review_suggest import add_suggestions, ai_available, recheck_saved
    review = add_suggestions(user, to_review(user))
    so = preview(user)
    return {
        "statements_only": {"on": so["on"], "typed_in": so["typed_in"], "typed_in_total": so["typed_in_total"],
                            "from_statements": so["from_statements"], "pending": so["pending"]},
        "duplicates": dups, "not_counted": missing, "to_review": review, "ai_suggest": ai_available(user),
        "recheck": _with_rows(user, recheck_saved(user)),
        "count": len(dups) + len(missing) + len(review) + (0 if is_on(user) or not so["typed_in"] else 1),
    }


def count(user):
    """The number for the badge (cheap enough for every page load)."""
    from .statements_only import is_on, typed_in
    n = len(duplicates(user)) + len(not_counted(user)) + len(to_review(user))
    return n + (0 if is_on(user) or not typed_in(user).exists() else 1)


def _expense_from(user, t, category):
    e = Expense.objects.create(user=user, title=t.title, amount=-t.amount, category=category or t.category or "Other",
                               date=t.date, notes=f"Imported from {t.statement.filename}")
    t.expense, t.kind, t.category = e, "expense", e.category
    t.save(update_fields=["expense", "kind", "category"])
    return e


def resolve(user, action, ids=None, category="", merchant="", remember=True):
    """Act on one review item. Returns {"ok", "message"}.
      remove_expenses / remove_income  ids = the duplicate entries to delete
      not_duplicate      merchant = the item's key: it's fine, don't show it again
      count              ids = statement rows to save as expenses (category optional)
      categorize         merchant + category: a rule for every past and future row (remember=False: just these ids)
      not_spending       merchant: a rule marking it own money moving (or just mark these ids reviewed)
      leave              ids: leave them as they are; they don't come back"""
    from activity.context import activity_context
    from .categories import usable
    ids = [int(i) for i in (ids or []) if str(i).isdigit()]
    if action != "not_duplicate" and GENERIC.match(merchant or ""):
        remember = False                          # bank wording: only the rows shown
    if category and category not in usable(user):
        return {"ok": False, "message": f"'{category}' isn't one of your categories."}
    with transaction.atomic(), activity_context(source="app", reason="Review"):
        if action in ("remove_expenses", "remove_income"):
            model = Expense if action == "remove_expenses" else Income
            n, _ = model.objects.filter(user=user, id__in=ids).delete()
            return {"ok": True, "message": f"Removed {n} duplicate{'s' if n != 1 else ''}."}
        if action == "not_duplicate":
            ReviewDismissed.objects.get_or_create(user=user, key=str(merchant)[:200])
            return {"ok": True, "message": "Kept both; it won't come up again."}
        rows = list(StatementTransaction.objects.filter(user=user, id__in=ids).select_related("statement", "expense"))
        if action == "count":
            made = [_expense_from(user, t, category) for t in rows if t.expense_id is None and t.amount < 0]
            if category and merchant and remember:
                _rule(user, merchant, category=category, treat_as="spending")
            return {"ok": True, "message": f"Counted {len(made)} as spending."}
        if action == "categorize":
            if not category:
                return {"ok": False, "message": "Pick a category."}
            ruled = remember and merchant and len(merchant) >= 3 and _rule(user, merchant, category=category).get("ok")
            for t in rows:                           # these rows too, even if the name didn't match them all
                if t.expense is not None:
                    t.expense.category = category
                    t.expense.save(update_fields=["category"])
                t.category, t.reviewed = category, True
                t.save(update_fields=["category", "reviewed"])
            return {"ok": True, "message": f"Everything from {merchant} is now {category}, past and future." if ruled
                    else f"Set {len(rows)} to {category}."}
        if action == "not_spending":
            if remember and merchant and len(merchant) >= 3:
                _rule(user, merchant, treat_as="transfer")
            StatementTransaction.objects.filter(user=user, id__in=ids).update(reviewed=True)
            return {"ok": True, "message": "Marked as your own money moving, not spending."}
        if action == "leave":
            n = StatementTransaction.objects.filter(user=user, id__in=ids).update(reviewed=True)
            return {"ok": True, "message": f"Left {n} as {'they are' if n != 1 else 'it is'}."}
    return {"ok": False, "message": "Unknown action."}


def _rule(user, merchant, category="", treat_as=""):
    from assistant.personal import add_rule
    return add_rule(user, merchant, category=category, treat_as=treat_as)
