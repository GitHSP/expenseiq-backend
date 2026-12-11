"""
Transfers to India: every payment in rupees (Planner bills in INR, RDs, chits,
INR insurance and loans) gathered into one or two international transfers a
month, each sent on a payday early enough to arrive before its payments are due.

GET /api/fp/india-transfers/?inr_per_cad=62.5
"""
from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

LEAD_DAYS = 3            # an international transfer can take 1-2 business days: send at least 3 days early
SHARE_LIMIT = Decimal("0.5")    # one transfer taking more than half a paycheque: suggest two


def _month_add(y, m, n):
    m += n
    return y + (m - 1) // 12, (m - 1) % 12 + 1


def rupee_payments(user, today):
    """[{label, amount (INR), due_day or None, kind}] for everything paid monthly in rupees."""
    from .investments import last_payment_date, summarize
    from .services import recurring_end
    from .models import Debt, Investment, RecurringItem
    out, linked_rec = [], set()
    for inv in Investment.objects.filter(user=user, is_active=True, currency="INR").select_related("recurring_item"):
        if inv.payment_frequency != "monthly":
            continue
        s = summarize(inv, today)
        if inv.kind == "chit":
            if not s.get("payments_left"):
                continue
            amount = Decimal(s["per_month_estimate"])
        elif inv.kind == "rd":
            if s.get("matured"):
                continue
            amount = Decimal(inv.payment)
        elif inv.kind == "insurance":
            if s.get("payments_left") == 0:
                continue
            amount = Decimal(inv.payment)
        else:
            continue
        if inv.recurring_item_id:
            linked_rec.add(inv.recurring_item_id)
        # The Planner's due day if it's linked there; otherwise the deposit falls on the
        # same day each month as the start date.
        due_day = inv.recurring_item.due_day if inv.recurring_item and inv.recurring_item.due_day else None
        out.append({"label": inv.name, "amount": amount, "kind": inv.kind,
                    "due_day": due_day or (inv.start_date.day if inv.start_date else None),
                    "ends": min([d for d in (last_payment_date(inv), inv.recurring_item and recurring_end(inv.recurring_item)) if d],
                                default=None)})
    debts_with_rec = set()
    for rec in RecurringItem.objects.filter(user=user, is_active=True, original_currency="INR").exclude(category="income"):
        if rec.debt_id:
            debts_with_rec.add(rec.debt_id)
        if rec.id in linked_rec or rec.frequency != "monthly" or rec.original_amount is None:
            continue
        out.append({"label": rec.label, "amount": Decimal(rec.original_amount), "kind": "bill", "due_day": rec.due_day,
                    "ends": recurring_end(rec)})
    for d in Debt.objects.filter(user=user, is_active=True, original_currency="INR", current_balance__gt=0):
        if d.id in debts_with_rec or d.original_minimum_payment is None:
            continue
        out.append({"label": d.name, "amount": Decimal(d.original_minimum_payment), "kind": "loan", "due_day": d.due_day,
                    "ends": None})
    return sorted(out, key=lambda r: (r["due_day"] or 0, r["label"]))


def paydays(user, start, end):
    """[(date, CAD amount)] for pay from the Planner's income, start..end."""
    from .services import _desired_items
    out = {}
    y, m = start.year, start.month
    while date(y, m, 1) <= end:
        desired, _ = _desired_items(user, y, m)
        last = monthrange(y, m)[1]
        for _, f in desired:
            if f["category"] == "income" and f["due_day"]:
                d = date(y, m, min(f["due_day"], last))
                if start <= d <= end:
                    out[d] = out.get(d, Decimal("0")) + Decimal(f["amount"])
        y, m = _month_add(y, m, 1)
    return sorted(out.items())


def _send_on(pays, latest):
    """The last payday on or before `latest`."""
    ok = [p for p in pays if p[0] <= latest]
    return ok[-1] if ok else None


def _transfer(items, pays, rate, today):
    latest = min(i["due"] for i in items) - timedelta(days=LEAD_DAYS)
    pay = _send_on(pays, latest)
    late = False
    if pay is None or pay[1] is None:
        # No payday 3 days ahead: a payday still before the first due date beats sending from the balance
        # (a fast transfer makes it); only with no such payday is it today, from the balance.
        first_due = min(i["due"] for i in items)
        payday = _send_on([p for p in pays if p[1] is not None], first_due - timedelta(days=1))
        if payday:
            pay, late = payday, payday[0] > latest
        elif pay is None:
            pay, late = (today, None), True
    total = sum((i["amount"] for i in items), Decimal("0"))
    cad = (total / rate).quantize(Decimal("0.01")) if rate else None
    return {
        "send_on": pay[0].isoformat() if pay else None,
        "send_by": latest.isoformat(),
        "paycheque": str(pay[1]) if pay and pay[1] is not None else None,
        "total_inr": str(total.quantize(Decimal("0.01"))),
        "total_cad": str(cad) if cad is not None else None,
        "share": float((cad / pay[1]).quantize(Decimal("0.001"))) if cad is not None and pay and pay[1] else None,
        "from_balance": bool(pay and pay[1] is None),
        "late": late,
        "covers": [{"label": i["label"], "amount": str(i["amount"]), "due": i["due"].isoformat()} for i in items],
    }


def plan_month(items, pays, y, m, rate, today):
    last = monthrange(y, m)[1]
    dated = [{**i, "due": date(y, m, min(i["due_day"] or 1, last))} for i in items]
    dated = [i for i in dated if i["due"] >= today]          # already due this month: assumed paid
    if not dated:
        return None
    dated.sort(key=lambda i: (i["due"], i["label"]))
    one = _transfer(dated, pays, rate, today)
    best = None
    for k in range(1, len(dated)):
        a, b = _transfer(dated[:k], pays, rate, today), _transfer(dated[k:], pays, rate, today)
        if not a["send_on"] or not b["send_on"] or a["send_on"] == b["send_on"]:
            continue
        # The most even split across the two paycheques.
        score = max(a["share"] or 0, b["share"] or 0) if rate else abs(Decimal(a["total_inr"]) - Decimal(b["total_inr"]))
        if best is None or score < best[0]:
            best = (score, a, b)
    two = [best[1], best[2]] if best else None
    if two and one["share"] is not None and Decimal(str(one["share"])) > SHARE_LIMIT:
        pick, why = "two", (f"One transfer would take {one['share']:.0%} of that paycheque; splitting it across two "
                            "paydays keeps enough for your other bills.")
    elif one["late"]:
        pick, why = "one", ("It's tight: the payday is less than 3 days before the first due date, so use a fast "
                            "transfer that day. Next month there's time to send it earlier.")
    elif two and one["share"] is None:
        pick, why = "one", "One transfer means one fee. Split it if that paycheque feels too tight."
    else:
        pick, why = "one", "One transfer covers everything, with one fee, and fits comfortably in that paycheque."
    return {"month": f"{y}-{m:02d}", "one": one, "two": two, "recommended": pick, "why": why}


def india_transfers(user, today, rate=None, months=2):
    items = rupee_payments(user, today)
    no_due = [i for i in items if not i["due_day"]]
    out_months = []
    y, m = today.year, today.month
    # This month only if something is still to come; otherwise start next month.
    if not any(i["due_day"] and date(y, m, min(i["due_day"], monthrange(y, m)[1])) >= today for i in items):
        y, m = _month_add(y, m, 1)
    for n in range(months):
        yy, mm = _month_add(y, m, n)
        pays = paydays(user, date(*_month_add(yy, mm, -1), 1), date(yy, mm, monthrange(yy, mm)[1]))
        # Nothing can be sent in the past; today counts as "now, from your balance".
        pays = [p for p in pays if p[0] >= today]
        if not pays or pays[0][0] != today:
            pays = [(today, None)] + pays
        # Something whose last payment was in an earlier month isn't sent any more.
        month_items = [i for i in [i for i in items if i["due_day"]] + no_due
                       if not i["ends"] or (yy, mm) <= (i["ends"].year, i["ends"].month)]
        planned = plan_month(month_items, pays, yy, mm, rate, today) if month_items else None
        if planned:
            out_months.append(planned)
    total = sum((i["amount"] for i in items), Decimal("0"))
    return {
        "lead_days": LEAD_DAYS, "inr_per_cad": float(rate) if rate else None,
        "payments": [{"label": i["label"], "amount": str(i["amount"]), "due_day": i["due_day"], "kind": i["kind"]} for i in items],
        "no_due_day": [i["label"] for i in no_due],
        "total_inr": str(total.quantize(Decimal("0.01"))),
        "total_cad": str((total / rate).quantize(Decimal("0.01"))) if rate else None,
        "months": out_months,
    }


class IndiaTransfersView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .day_views import local_now
        rate = None
        try:
            v = Decimal(request.query_params.get("inr_per_cad", ""))
            if 1 < v < 1000:
                rate = v
        except InvalidOperation:
            pass
        if rate is None:
            try:
                from assistant.tools import _server_rates
                r = (_server_rates() or {}).get("INR")
                rate = Decimal(str(r)) if r else None
            except Exception:
                rate = None
        return Response(india_transfers(request.user, local_now(request.user).date(), rate))
