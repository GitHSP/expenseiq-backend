# expenses/statement_breakdown.py
#
# One month, straight from the uploaded statements, across every account:
# where the money went (spending by category, money sent abroad, interest and
# fees) and what wasn't spending (card payments, own transfers), next to what
# came in. Each copy of a row from overlapping statements is counted once.

import re
from calendar import monthrange
from datetime import date
from decimal import Decimal

from .income_policy import counts_as_income, deposit_class, income_words, is_charge
from .models import Account, MerchantRule, StatementTransaction
from .rules import CARD_PAYMENT_RE, bill_share, is_shared, shared_matchers, shares_set
from .statements_only import is_on

D0 = Decimal("0")
ABROAD = "Abroad Expense"
# A bank row paying a credit card (the card's own statement shows it too).
CARD_RE = re.compile(r"\bVISA\b|MASTERCARD|\bAMEX\b|AMERICAN EXPRESS|\bMBNA\b|CREDIT CARD|\bCARD\b|"
                     r"CAPITAL ONE|TRIANGLE|ROGERS BANK|\bPC ?FINANCIAL\b|NEO ?FINANCIAL", re.I)


def _money(v):
    return str(Decimal(v).quantize(Decimal("0.01")))


def _bounds(ym):
    y, m = (int(x) for x in ym.split("-"))
    return date(y, m, 1), date(y, m, monthrange(y, m)[1])


def months(user):
    """Months with statement rows, newest first."""
    seen = StatementTransaction.objects.filter(user=user).dates("date", "month", order="DESC")
    return [f"{d.year}-{d.month:02d}" for d in seen]


class _Section:
    def __init__(self, key, title, counted, note=""):
        self.key, self.title, self.counted, self.note = key, title, counted, note
        self.groups = {}

    def add(self, group, amount, tx):
        g = self.groups.setdefault(group, {"total": D0, "items": []})
        g["total"] += amount
        g["items"].append({"id": tx.id, "date": tx.date.isoformat(), "title": tx.title,
                           "account": tx.account.name, "amount": _money(amount)})

    def out(self):
        groups = sorted(self.groups.items(), key=lambda kv: -abs(kv[1]["total"]))
        total = sum((g["total"] for _, g in groups), D0)
        return {"key": self.key, "title": self.title, "counted": self.counted, "note": self.note,
                "total": _money(total),
                "groups": [{"name": name, "total": _money(g["total"]), "count": len(g["items"]),
                            "items": sorted(g["items"], key=lambda i: i["date"])} for name, g in groups]}


def breakdown(user, ym=None):
    available = months(user)
    ym = ym if ym in available else (available[0] if available else f"{date.today():%Y-%m}")
    start, end = _bounds(ym)
    words = income_words(user)
    saved_only = is_on(user)
    roommates = shared_matchers(user)
    friends = shared_matchers(user, "friend")
    bill_rules = list(MerchantRule.objects.filter(user=user, treat_as="bill"))
    at_share = shares_set(user)
    card_names = [w.lower() for a in Account.objects.filter(user=user, kind="credit_card")
                  for w in re.findall(r"[A-Za-z]{4,}", a.name)]

    spending = _Section("spending", "Spending by category", True)
    abroad = _Section("abroad", "Sent abroad", True, "Lemfi, Wise and other money transfers.")
    charges = _Section("charges", "Interest & fees", True, "Money lost to the banks.")
    cards = _Section("cards", "Card payments", False, "Paying off cards. The purchases already count above.")
    moved = _Section("transfers", "Own transfers", False, "Money moving between your own accounts.")
    money_in = _Section("in", "Money in", False)

    rows = (StatementTransaction.objects.filter(user=user, date__gte=start, date__lte=end)
            .select_related("account", "expense", "income").order_by("date", "id"))
    seen, bank_out, roommates_paid = set(), D0, D0
    for tx in rows:
        key = (tx.account_id, tx.date, tx.amount, tx.description.lower())
        if key in seen:
            continue                                   # the same row on an overlapping statement
        seen.add(key)
        text = f"{tx.title} {tx.description}"
        on_card = tx.account.kind == "credit_card"
        if tx.amount < 0 and not on_card:
            bank_out += -tx.amount
        if tx.kind == "transfer":
            if on_card:
                if tx.amount > 0:
                    cards.add(tx.account.name, tx.amount, tx)          # payment received on the card
                else:
                    moved.add("Out of cards", -tx.amount, tx)
            elif tx.amount < 0:
                looks_card = CARD_RE.search(text) or (CARD_PAYMENT_RE.search(text) and any(
                    n in text.lower() for n in card_names))
                if not looks_card:
                    moved.add("Out", -tx.amount, tx)
                # card payments are listed from the card's side
            else:
                moved.add("In", tx.amount, tx)
            continue
        if tx.amount > 0:
            if on_card:
                spending.add("Refunds", -tx.amount, tx)                # a refund lowers spending
                continue
            if roommates and is_shared(text, roommates):
                money_in.add("Roommates (toward bills)", tx.amount, tx)
                if not at_share:
                    roommates_paid += tx.amount
                continue
            if friends and is_shared(text, friends):
                money_in.add("From friends", tx.amount, tx)
                continue
            if counts_as_income(tx.kind, text, words, saved_only):
                money_in.add(f"Income: {tx.income.category if tx.income else tx.category or 'Other'}", tx.amount, tx)
            elif deposit_class(text, words) == "refund":
                spending.add("Refunds", -tx.amount, tx)
            else:
                money_in.add("Other money in (not income)", tx.amount, tx)
            continue
        value = -tx.amount
        if is_charge(text):
            charges.add("Interest" if "interest" in text.lower() else "Fees", value, tx)
            continue
        if tx.expense is not None:
            value = tx.expense.amount                  # saved at the user's share of a shared bill
        else:
            share = bill_share(bill_rules, text, value)
            if share is not None:
                value = share
        category = (tx.expense.category if tx.expense else tx.category) or "Other"
        (abroad if category == ABROAD else spending).add(category, value, tx)

    if roommates_paid:
        spending.groups.setdefault("Roommates paid back", {"total": D0, "items": []})["total"] -= roommates_paid
    sections = [s.out() for s in (spending, abroad, charges, cards, moved, money_in)]
    counted = sum((Decimal(s["total"]) for s in sections if s["counted"]), D0)
    income = sum((Decimal(g["total"]) for g in sections[-1]["groups"] if g["name"].startswith("Income")), D0)
    return {"month": ym, "months": available, "sections": sections,
            "spent": _money(counted), "income": _money(income), "left": _money(income - counted),
            "bank_out": _money(bank_out), "statements_only": saved_only}
