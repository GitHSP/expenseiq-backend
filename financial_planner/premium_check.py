"""
Premium matching: for each investment that's paid regularly (insurance premiums,
RD instalments, investment-account deposits), check each payment due in the last
few months against the imported bank and card statements:

  paid       - a payment out of about the right amount near the due date
  different  - a payment that names it, but for a different amount
  missing    - the statements cover that date and nothing matches
  waiting    - no statement covers that date yet (or it's too recent to tell)

Rupee investments are paid from India, so they're checked against the
"Transfers to India" record (RupeePaymentSent) instead.
Reads only; nothing is changed.
"""
from datetime import timedelta
from decimal import Decimal
import re

from .investments import PER_YEAR, STEP_DAYS, add_months, last_payment_date

BEFORE, AFTER = 7, 10            # days a payment may post before / after its due date
MONTHS_BACK = 6
# Words in names that don't identify who's paid.
GENERIC = {"insurance", "policy", "life", "plan", "savings", "saving", "deposit", "deposits", "monthly", "premium",
           "recurring", "account", "fund", "the", "and", "for", "investment", "investments", "auto", "payment",
           "bank", "emergency", "universal", "term", "whole"}
KINDS = ("insurance", "rd", "portfolio")


def _due_dates(inv, since, today):
    """Every date a payment falls due from `since` to `today`."""
    last = last_payment_date(inv)
    out, step = [], STEP_DAYS.get(inv.payment_frequency)
    if step:
        d = inv.start_date
        if d < since:
            d += timedelta(days=step * ((since - d).days // step))
        while d <= today:
            if d >= since:
                out.append(d)
            d += timedelta(days=step)
    else:
        every = 12 // PER_YEAR.get(inv.payment_frequency, 12)
        n = 0
        while True:
            d = add_months(inv.start_date, n * every)
            if d > today:
                break
            if d >= since:
                out.append(d)
            n += 1
    return [d for d in out if d >= inv.start_date and (last is None or d <= last)]


def _words(*names):
    out = set()
    for n in names:
        for w in re.findall(r"[a-z0-9]+", (n or "").lower()):
            if w not in GENERIC and (len(w) >= 3 or w in ("ia",)):
                out.add(w)
    return out


def _names_it(text, words):
    t = " ".join(re.findall(r"[a-z0-9]+", (text or "").lower()))
    return any(re.search(rf"\b{re.escape(w)}\b", t) for w in words)


def check(user, today=None, months=MONTHS_BACK):
    """[{investment...}] for every active investment paid regularly."""
    from django.utils import timezone
    from expenses.models import Statement, StatementTransaction
    from .models import Investment, RupeePaymentSent
    today = today or timezone.localdate()
    since = add_months(today.replace(day=1), -(months - 1))

    txns = list(StatementTransaction.objects.filter(user=user, amount__lt=0, date__gte=since - timedelta(days=BEFORE))
                .exclude(kind="duplicate").select_related("account"))
    periods_by_account = {}
    for s in Statement.objects.filter(user=user, period_end__gte=since - timedelta(days=BEFORE)):
        periods_by_account.setdefault(s.account_id, []).append((s.period_start, s.period_end))
    all_periods = [p for ps in periods_by_account.values() for p in ps]
    sent = list(RupeePaymentSent.objects.filter(user=user))
    used = set()

    invs = [i for i in Investment.objects.filter(user=user, is_active=True, kind__in=KINDS)
            .select_related("recurring_item").order_by("kind", "name") if Decimal(i.payment or 0) > 0]
    out = []
    for inv in invs:
        rec = inv.recurring_item
        words = _words(inv.name, inv.provider, rec.label if rec else "")
        dues = _due_dates(inv, since, today)
        rows = []
        if inv.currency != "CAD":
            label = (rec.label if rec else inv.name).lower()
            for d in dues:
                hit = next((s for s in sent if s.month == f"{d:%Y-%m}" and (s.label.lower() == label or _names_it(s.label, words))), None)
                status = "paid" if hit else ("waiting" if (d.year, d.month) == (today.year, today.month) else "missing")
                rows.append({"due": d.isoformat(), "status": status, "expected": str(inv.payment),
                             "paid_on": hit.sent_on.isoformat() if hit else None,
                             "amount": str(hit.amount) if hit else None, "where": "Transfers to India" if hit else None})
            source = "transfers"
        else:
            expected = Decimal(inv.payment)
            tol = max(Decimal("1.00"), expected * Decimal("0.01"))
            # The account it's paid from, once a payment has been found there.
            home = None
            for d in dues:
                near = [t for t in txns if t.id not in used and d - timedelta(days=BEFORE) <= t.date <= d + timedelta(days=AFTER)]
                named = [t for t in near if _names_it(f"{t.description} {t.title}", words)]
                exact = [t for t in near if abs(-t.amount - expected) <= tol]
                pick = sorted([t for t in exact if t in named] or exact, key=lambda t: abs((t.date - d).days))
                hit, status = None, None
                if pick and (pick[0] in named or len(exact) == 1 or not words):
                    hit, status = pick[0], "paid"
                elif named:
                    hit, status = min(named, key=lambda t: abs((t.date - d).days)), "different"
                if hit:
                    used.add(hit.id)
                    home = home or hit.account_id
                    rows.append({"due": d.isoformat(), "status": status, "expected": str(expected),
                                 "paid_on": hit.date.isoformat(), "amount": str(-hit.amount),
                                 "where": hit.account.name, "description": hit.description[:80]})
                    continue
                periods = periods_by_account.get(home) if home else all_periods
                covered = bool(periods) and any(s <= d and e >= min(d + timedelta(days=AFTER), today) for s, e in periods)
                rows.append({"due": d.isoformat(), "status": "missing" if covered else "waiting",
                             "expected": str(expected), "paid_on": None, "amount": None, "where": None})
            source = "statements"
        counts = {k: sum(1 for r in rows if r["status"] == k) for k in ("paid", "different", "missing", "waiting")}
        paid = [r for r in rows if r["paid_on"]]
        out.append({"id": inv.id, "name": inv.name, "kind": inv.kind, "currency": inv.currency,
                    "payment": str(inv.payment), "frequency": inv.payment_frequency, "checked_against": source,
                    "payments": rows[::-1], **counts,
                    "last_paid": max((r["paid_on"] for r in paid), default=None),
                    "ok": not counts["missing"] and not counts["different"]})
    return {"since": since.isoformat(), "investments": out,
            "issues": sum(1 for i in out if not i["ok"]),
            "note": "Checked against your imported statements. \"Waiting\" means no statement covers that date yet."}


def describe(result):
    """One line per investment with something to look at, for Aurora and the brief."""
    lines = []
    for i in result["investments"]:
        for r in i["payments"]:
            if r["status"] == "missing":
                lines.append(f"{i['name']}: no payment found for {r['due']} (expected {r['expected']} {i['currency']}).")
            elif r["status"] == "different":
                lines.append(f"{i['name']}: paid {r['amount']} on {r['paid_on']} instead of {r['expected']} {i['currency']}.")
    return lines
