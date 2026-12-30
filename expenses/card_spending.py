"""
Credit cards: the payment is the expense, not the purchases.

Spending counts money leaving the bank. A card purchase isn't an expense on
its own: the row stays on the card's statement (kind "card", with its
category) for the card analysis, and what's spent on the cards is counted
when the bank pays the card, as one "Credit card payment" expense per
payment ("CIBC Visa payment $523").

sync(user) brings everything already imported in line and is safe to run
again: after every upload, and once on deploy for what was imported before.
"""
import re
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from django.db import transaction

from activity.context import activity_context

from .models import Account, Expense, StatementTransaction

CATEGORY = "Credit card payment"
IMPORTED = "Imported from"
MATCH_DAYS = 5
D0 = Decimal("0")

# A bank row that pays a credit card.
CARD_RE = re.compile(r"\bVISA\b|MASTERCARD|\bAMEX\b|AMERICAN EXPRESS|\bMBNA\b|CREDIT CARD|\bCARD\b|"
                     r"CAPITAL ONE|TRIANGLE|ROGERS BANK|\bPC ?FINANCIAL\b|NEO ?FINANCIAL", re.I)
PAYMENT_RE = re.compile(r"\bPAYMENT\b|\bPAIEMENT\b|\bPMT\b|\bPYMT\b", re.I)
# "INTERNET BILL PAY VISA, SCOTIABANK": a card paid through online banking, without the word payment.
BILL_PAY_CARD_RE = re.compile(r"\bBILL ?PAY(?:MENT)?\b.{0,25}?(?:\bVISA\b(?! DEBIT)|MASTERCARD|\bAMEX\b|AMERICAN EXPRESS|\bMBNA\b)", re.I)
DEBIT_RE = re.compile(r"VISA DEBIT|DEBIT CARD|DEBIT PURCHASE|\bPOS\b", re.I)


def card_name(account):
    return account.name.split("•")[0].strip() if account else ""


def _cards(user):
    from .card_debts import _card_words
    return [(a, [w for w in _card_words(a) if w]) for a in Account.objects.filter(user=user, kind="credit_card")]


def _credits(user):
    """Payments received on the cards, by amount: [(date, account)]."""
    out = defaultdict(list)
    for tx in (StatementTransaction.objects.filter(user=user, account__kind="credit_card", amount__gt=0, kind="transfer")
               .select_related("account")):
        out[tx.amount].append((tx.date, tx.account))
    return out


def which_card(tx, cards, credits):
    """(is a card payment, card account or None) for a money-out bank row."""
    text = f"{tx.title} {tx.description}".upper()
    if DEBIT_RE.search(text):
        return False, None
    named = next((a for a, words in cards if any(w in text for w in words)), None)
    credited = next((a for d, a in credits.get(-tx.amount, []) if abs((d - tx.date).days) <= MATCH_DAYS), None)
    card = named or credited
    if tx.kind == "transfer":
        return bool(card or CARD_RE.search(text)), card
    # Not marked as a transfer when imported: it needs to read like a payment too.
    if BILL_PAY_CARD_RE.search(text) or ((named or CARD_RE.search(text)) and PAYMENT_RE.search(text)):
        return True, card
    return credited is not None and bool(PAYMENT_RE.search(text)), card


def bank_payments(user):
    """Bank rows paying a card that aren't an expense yet: [(row, card or None)].
    Each payment once, even when overlapping statements list it twice."""
    cards, credits = _cards(user), _credits(user)
    done = set(StatementTransaction.objects.filter(user=user, expense__category=CATEGORY)
               .values_list("account_id", "date", "amount", "description"))
    done = {(a, d, amt, desc.lower()) for a, d, amt, desc in done}
    typed = list(Expense.objects.filter(user=user, pending=False).exclude(notes__startswith=IMPORTED)
                 .values_list("amount", "date"))
    rows = (StatementTransaction.objects.filter(user=user, amount__lt=0, expense__isnull=True,
                                                kind__in=("transfer", "skipped", "duplicate"))
            .exclude(account__kind="credit_card").select_related("account", "statement").order_by("date", "id"))
    out = []
    for tx in rows:
        key = (tx.account_id, tx.date, tx.amount, tx.description.lower())
        if key in done:
            continue
        ok, card = which_card(tx, cards, credits)
        if not ok:
            continue
        if tx.kind == "duplicate" and any(a == -tx.amount and abs((d - tx.date).days) <= MATCH_DAYS for a, d in typed):
            continue                          # the payment was typed in and that entry stays
        done.add(key)
        out.append((tx, card))
    return out


def card_rows_to_move(user):
    """Card statement rows still saved as expenses (or waiting to be sorted)."""
    return (StatementTransaction.objects.filter(user=user, account__kind="credit_card",
                                                kind__in=("expense", "skipped", "duplicate"))
            .select_related("expense"))


def refile_bill_payments(user):
    """Payments to a card that were saved as an ordinary bill ("INTERNET BILL PAY VISA")
    become card payments. Returns how many."""
    rows = [tx for tx in StatementTransaction.objects.filter(user=user, amount__lt=0, kind="expense", expense__isnull=False)
            .exclude(account__kind="credit_card").exclude(expense__category=CATEGORY).select_related("expense")
            if BILL_PAY_CARD_RE.search(tx.description or tx.title)]
    if not rows:
        return 0
    cards, credits = _cards(user), _credits(user)
    for tx in rows:
        card = which_card(tx, cards, credits)[1]
        tx.expense.title = f"{card_name(card)} payment"[:255] if card else "Credit card payment"
        tx.expense.category = tx.category = CATEGORY
        tx.expense.save(update_fields=["title", "category"])
        tx.save(update_fields=["category"])
    return len(rows)


def _closest(pending, amount, day, used):
    best = None
    for p in pending:
        if p.id in used or p.amount != amount:
            continue
        gap = abs((p.date - day).days)
        if gap <= MATCH_DAYS and (best is None or gap < best[0]):
            best = (gap, p)
    return best[1] if best else None


def sync(user):
    """Move card purchases out of Expenses and count card payments instead.
    Returns counts (all zero when nothing needed changing)."""
    from .statements_only import replace_pending
    stats = {"card_rows": 0, "expenses_removed": 0, "removed_total": D0,
             "payments": 0, "payments_total": D0, "temporary_removed": 0}
    with transaction.atomic(), activity_context(source="import", quiet={"expense"}):
        pending = list(Expense.objects.filter(user=user, pending=True))
        used = set()
        for tx in card_rows_to_move(user):
            fields = {"kind": "card", "expense": None}
            if tx.expense is not None:
                stats["expenses_removed"] += 1
                stats["removed_total"] += tx.expense.amount
                if tx.expense.category:
                    fields["category"] = tx.expense.category
                tx.expense.delete()
            elif tx.amount < 0:
                # A temporary entry typed in for this purchase: the payment counts it now.
                p = _closest(pending, -tx.amount, tx.date, used)
                if p:
                    used.add(p.id)
                    if p.category and p.category != "Other" and (not tx.category or tx.category == "Other"):
                        fields["category"] = p.category
            for f, v in fields.items():
                setattr(tx, f, v)
            tx.save(update_fields=list(fields))
            stats["card_rows"] += 1
        if used:
            Expense.objects.filter(id__in=used).delete()
            stats["temporary_removed"] += len(used)

        stats["refiled"] = refile_bill_payments(user)
        created = []
        for tx, card in bank_payments(user):
            title = f"{card_name(card)} payment" if card else "Credit card payment"
            e = Expense.objects.create(user=user, title=title[:255], amount=-tx.amount, category=CATEGORY,
                                       date=tx.date, tags=["imported"],
                                       notes=f"{IMPORTED} {tx.statement.filename}"[:500])
            tx.expense, tx.kind, tx.category = e, "expense", CATEGORY
            tx.save(update_fields=["expense", "kind", "category"])
            created.append(e)
            stats["payments"] += 1
            stats["payments_total"] += e.amount
        if created:
            stats["temporary_removed"] += replace_pending(user, created)
            # A typed-in card payment's category isn't kept: it's always a card payment.
            Expense.objects.filter(id__in=[e.id for e in created]).exclude(category=CATEGORY).update(category=CATEGORY)
            StatementTransaction.objects.filter(expense__in=created).update(category=CATEGORY)
    stats["removed_total"] = str(stats["removed_total"])
    stats["payments_total"] = str(stats["payments_total"])
    return stats


# ── Analysis ─────────────────────────────────────────────

def _money(v):
    return str(Decimal(v).quantize(Decimal("0.01")))


def analysis(user, months=6, today=None):
    """Card purchases from the card statements: by card, category and
    merchant, month by month, plus interest and fees, next to what was paid
    to the cards from the bank. Copies from overlapping statements once."""
    from .income_policy import is_charge
    today = today or date.today()
    y, m = today.year, today.month - (months - 1)
    while m < 1:
        y, m = y - 1, m + 12
    start = date(y, m, 1)
    keys = []
    yy, mm = y, m
    for _ in range(months):
        keys.append(f"{yy}-{mm:02d}")
        yy, mm = (yy + 1, 1) if mm == 12 else (yy, mm + 1)

    by_month = {k: {"month": k, "purchases": D0, "charges": D0, "refunds": D0, "paid": D0} for k in keys}
    cards, categories, merchants = {}, defaultdict(lambda: D0), {}
    seen = set()
    rows = (StatementTransaction.objects.filter(user=user, account__kind="credit_card", date__gte=start)
            .select_related("account").order_by("date", "id"))
    for tx in rows:
        key = (tx.account_id, tx.date, tx.amount, tx.description.lower())
        if key in seen:
            continue
        seen.add(key)
        ym = f"{tx.date.year}-{tx.date.month:02d}"
        if ym not in by_month:
            continue
        month = by_month[ym]
        c = cards.setdefault(tx.account_id, {"id": tx.account_id, "name": card_name(tx.account), "purchases": D0,
                                              "charges": D0, "refunds": D0, "paid": D0, "count": 0})
        text = f"{tx.title} {tx.description}"
        if tx.amount > 0:
            if tx.kind == "transfer":
                c["paid"] += tx.amount
            else:
                c["refunds"] += tx.amount
                month["refunds"] += tx.amount
                categories[tx.category or "Other"] -= tx.amount
            continue
        value = -tx.amount
        if tx.kind == "transfer":
            continue                          # money moved off the card (a cash advance to the bank)
        if is_charge(text):
            c["charges"] += value
            month["charges"] += value
            continue
        c["purchases"] += value
        c["count"] += 1
        month["purchases"] += value
        categories[tx.category or "Other"] += value
        name = tx.title or tx.description
        mk = name.lower()
        mer = merchants.setdefault(mk, {"name": name, "total": D0, "count": 0, "category": tx.category or "Other"})
        mer["total"] += value
        mer["count"] += 1

    paid_rows = (StatementTransaction.objects.filter(user=user, expense__category=CATEGORY, date__gte=start)
                 .select_related("expense"))
    for tx in paid_rows:
        ym = f"{tx.date.year}-{tx.date.month:02d}"
        if ym in by_month:
            by_month[ym]["paid"] += tx.expense.amount

    total = {"purchases": sum((c["purchases"] for c in cards.values()), D0),
             "charges": sum((c["charges"] for c in cards.values()), D0),
             "refunds": sum((c["refunds"] for c in cards.values()), D0),
             "paid": sum((mo["paid"] for mo in by_month.values()), D0)}
    debts = {a.id: a for a in Account.objects.filter(user=user, kind="credit_card").select_related("debt")}
    for c in cards.values():
        d = getattr(debts.get(c["id"]), "debt", None)
        c["balance"] = _money(d.current_balance) if d else None
        for f in ("purchases", "charges", "refunds", "paid"):
            c[f] = _money(c[f])
    return {
        "since": start.isoformat(),
        "months": [{k: (_money(v) if isinstance(v, Decimal) else v) for k, v in mo.items()} for mo in by_month.values()],
        "cards": sorted(cards.values(), key=lambda c: -Decimal(c["purchases"])),
        "categories": [{"name": n, "total": _money(v)} for n, v in sorted(categories.items(), key=lambda kv: -kv[1])
                       if v > 0],
        "merchants": [{**mer, "total": _money(mer["total"])}
                      for mer in sorted(merchants.values(), key=lambda x: -x["total"])[:12]],
        "total": {k: _money(v) for k, v in total.items()},
    }
