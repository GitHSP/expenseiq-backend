"""
A home-screen widget on the phone (through the Scriptable app on iPhone): a
few numbers read with a private key instead of the login. The key only reads
this summary, nothing else, and can be turned off or replaced from Profile.
Only a hash of the key is stored.

GET    /api/fp/widget/          header X-Widget-Key: the summary
GET    /api/fp/widget/key/      (logged in) is a key set up?
POST   /api/fp/widget/key/      (logged in) a new key, shown once (the old one stops working)
DELETE /api/fp/widget/key/      (logged in) turn the widget off
"""
import hashlib
import re
import secrets
from datetime import date, timedelta
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import Sum
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .once import reading_facts


class WidgetKey(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="widget_key")
    key_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used = models.DateTimeField(null=True, blank=True)


def _hash(key):
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _short(label):
    """'CIBC Visa payment ($50 below statement)' -> 'CIBC Visa payment': room is tight on a widget."""
    return re.sub(r"\s*\([^)]*\)\s*$", "", label).split(" — ")[0].strip() or label


def _money(v):
    return str(Decimal(v).quantize(Decimal("0.01")))


@reading_facts()
def build_widget(user, today=None):
    from expenses.models import Expense
    from .cashflow import build_cashflow
    from .reminders import _due_soon
    from .day_views import local_now
    today = today or local_now(user).date()

    flow = build_cashflow(user, days=45, today=today)
    pay = next((e for e in flow["events"] if e["amount"] > 0), None)
    payday = None
    if pay:
        when = date.fromisoformat(pay["date"])
        same_day = [e for e in flow["events"] if e["amount"] > 0 and e["date"] == pay["date"]]
        payday = {"date": pay["date"], "days": (when - today).days,
                  "amount": _money(sum((e["amount"] for e in same_day), Decimal("0")))}

    bills = [{"label": _short(b["label"]), "date": b["date"], "days": b["days"], "amount": _money(b["amount"])}
             for b in _due_soon(user, today, 31)[:7]]
    pays = [{"label": _short(e["label"]), "date": e["date"], "days": (date.fromisoformat(e["date"]) - today).days,
             "amount": _money(e["amount"])} for e in flow["events"] if e["amount"] > 0][:3]

    first = today.replace(day=1)
    last_first = (first - timedelta(days=1)).replace(day=1)
    # Last month up to the same day, so the two compare fairly.
    last_same = min(today.day, (first - timedelta(days=1)).day)
    spent = Expense.objects.filter(user=user, date__gte=first, date__lte=today).aggregate(s=Sum("amount"))["s"] or 0
    before = Expense.objects.filter(user=user, date__gte=last_first,
                                    date__lte=last_first.replace(day=last_same)).aggregate(s=Sum("amount"))["s"] or 0
    data = {
        "today": today.isoformat(), "currency": "CAD",
        "balance": {"now": _money(flow["start_balance"]), "source": flow["balance_source"],
                    "lowest": _money(flow["lowest"]), "lowest_date": flow["lowest_date"]},
        "payday": payday,
        "pays": pays,
        "bills": bills,
        "spent": {"month": _money(spent), "last_month_so_far": _money(before)},
    }
    data["view"] = layout(data, today)
    data["look"] = look(data, today)
    return data


# ── What the phone shows ─────────────────────────────────────────────
# The script on the phone only draws these parts, so the look can change here
# without pasting the script again. Parts: head, kpis, section, row, divider,
# spacer, foot. Tones: pos (money in), neg (money out), bad, muted.

DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def _cash(v, sign=False):
    v = Decimal(v)
    s = f"${abs(v):,.0f}"
    if v < 0:
        return "−" + s
    return ("+" + s) if sign else s


def _day(iso, today):
    d = date.fromisoformat(iso)
    n = (d - today).days
    return "Today" if n == 0 else "Tmrw" if n == 1 else f"{DAYS[d.weekday()]} {d.day}" if n < 7 else f"{MONTHS[d.month - 1]} {d.day}"


def layout(d, today):
    bal = d["balance"]
    low = Decimal(bal["lowest"])
    head = {"t": "head", "left": "GLACIER", "right": f"{DAYS[today.weekday()]}, {MONTHS[today.month - 1]} {today.day}"}
    balance = {"label": "Balance now", "value": _cash(bal["now"]),
               "note": (f"Short {_cash(-low)} by {_day(bal['lowest_date'], today)}" if low < 0
                        else f"Lowest {_cash(low)}"), "tone": "bad" if low < 0 else "muted"}
    pay = d["payday"]
    payday = ({"label": "Next pay", "value": _cash(pay["amount"], sign=True), "note": _day(pay["date"], today), "tone": "pos"}
              if pay else {"label": "Next pay", "value": "—", "note": "none in 45 days", "tone": "muted"})
    coming = sorted([{"date": b["date"], "left": b["label"], "right": _cash(-Decimal(b["amount"])), "tone": "neg"} for b in d["bills"]]
                    + [{"date": p["date"], "left": p["label"], "right": _cash(p["amount"], sign=True), "tone": "pos"} for p in d["pays"]],
                    key=lambda x: (x["date"], x["tone"] == "neg"))
    rows = [{"t": "row", "left": c["left"], "mid": _day(c["date"], today), "right": c["right"], "tone": c["tone"]} for c in coming]
    spent = Decimal(d["spent"]["month"])
    before = Decimal(d["spent"]["last_month_so_far"])
    spent_kpi = {"label": "Spent this month", "value": _cash(spent) if spent else "—",
                 "note": "nothing logged yet" if not spent else
                         (f"{_cash(abs(spent - before))} {'less' if spent <= before else 'more'} than last month" if before else ""),
                 "tone": "muted"}
    last_kpi = {"label": "Last month by now", "value": _cash(before) if before else "—", "note": "", "tone": "muted"}
    foot = {"t": "foot", "text": "Updated {time}"}
    if not rows:
        rows = [{"t": "row", "left": "Nothing due in the next month", "mid": "", "right": "", "tone": "muted"}]
    return {
        "small": [head, {"t": "kpis", "items": [balance]}, {"t": "spacer"}, *rows[:2]],
        "medium": [head, {"t": "kpis", "items": [balance, payday]}, {"t": "divider"}, *rows[:3], {"t": "spacer"}],
        "large": [head, {"t": "kpis", "items": [balance, payday]}, {"t": "divider"},
                  {"t": "section", "text": "COMING UP"}, *rows[:8], {"t": "spacer"}, {"t": "divider"},
                  {"t": "kpis", "items": [spent_kpi, last_kpi]}, foot],
    }


# ── The newer look (scripts copied since December 2026) ─────────────
# Same idea as `layout`, which older scripts still draw. Parts: head, figure,
# cols, line, label, item, item2, short, mini, total, spacer.

def _full(v, sign=False):
    v = Decimal(v)
    s = f"${abs(v):,.2f}"
    return "−" + s if v < 0 else ("+" + s) if sign else s


def _when(iso, today):
    s = _day(iso, today)
    return "Tomorrow" if s == "Tmrw" else s


def look(d, today):
    bal, pay = d["balance"], d["payday"]
    low = Decimal(bal["lowest"])
    low_day = _when(bal["lowest_date"], today) if bal["lowest_date"] else ""
    balance = {"t": "figure", "label": "Balance", "value": _full(bal["now"]), "main": True,
               "note": f"Short {_full(-low)} · {low_day}" if low < 0 else f"Lowest {_full(low)} · {low_day}",
               "tone": "bad" if low < 0 else "muted"}
    payday = {"t": "figure", "label": "Next pay", "value": _full(pay["amount"]) if pay else "—",
              "note": _when(pay["date"], today) if pay else "None in 45 days", "tone": "muted"}
    coming = sorted([{"date": b["date"], "name": b["label"], "amount": _full(b["amount"]), "tone": "text"} for b in d["bills"]]
                    + [{"date": p["date"], "name": p["label"], "amount": _full(p["amount"], sign=True), "tone": "pos"} for p in d["pays"]],
                    key=lambda x: (x["date"], x["tone"] == "text"))
    rows = [{**c, "date": _when(c["date"], today)} for c in coming]

    def items(kind, n):
        return [{"t": kind, **r} for r in rows[:n]] or [{"t": "label", "text": "Nothing due in the next month"}]

    head, line, spacer = {"t": "head"}, {"t": "line"}, {"t": "spacer"}
    total = {"t": "total", "name": "Spent this month", "amount": _full(d["spent"]["month"]),
             "note": f"Last month by now {_cash(d['spent']['last_month_so_far'])}"}
    return {
        "small": [head, balance, spacer, line, *items("short", 2)],
        "medium": [{"t": "cols", "left": [head, balance, {"t": "mini", "label": "Next pay", "text": f"{payday['value']} · {payday['note']}" if pay else payday["note"]}],
                    "right": items("item2", 3)}],
        "large": [head, {"t": "cols", "left": [balance], "right": [payday]}, line,
                  {"t": "label", "text": "Coming up"}, *items("item", 8), spacer, line, total],
    }


class WidgetView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        key = request.headers.get("X-Widget-Key", "")
        row = WidgetKey.objects.filter(key_hash=_hash(key)).select_related("user").first() if key else None
        if not row or not row.user.is_active:
            return Response({"error": "This widget key isn't valid. Make a new one in Glacier → Profile."},
                            status=status.HTTP_401_UNAUTHORIZED)
        WidgetKey.objects.filter(pk=row.pk).update(last_used=timezone.now())
        return Response(build_widget(row.user))


class WidgetKeyView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        row = WidgetKey.objects.filter(user=request.user).first()
        return Response({"active": bool(row), "created_at": row.created_at if row else None,
                         "last_used": row.last_used if row else None})

    def post(self, request):
        key = "gw_" + secrets.token_urlsafe(32)
        WidgetKey.objects.update_or_create(user=request.user, defaults={"key_hash": _hash(key), "last_used": None})
        return Response({"active": True, "key": key}, status=status.HTTP_201_CREATED)

    def delete(self, request):
        WidgetKey.objects.filter(user=request.user).delete()
        return Response({"active": False})
