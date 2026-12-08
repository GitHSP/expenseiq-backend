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


class WidgetKey(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="widget_key")
    key_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used = models.DateTimeField(null=True, blank=True)


def _hash(key):
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _money(v):
    return str(Decimal(v).quantize(Decimal("0.01")))


def build_widget(user, today=None):
    from expenses.models import Expense
    from .cashflow import build_cashflow
    from .reminders import _due_soon
    today = today or timezone.localdate()

    flow = build_cashflow(user, days=45, today=today)
    pay = next((e for e in flow["events"] if e["amount"] > 0), None)
    payday = None
    if pay:
        when = date.fromisoformat(pay["date"])
        same_day = [e for e in flow["events"] if e["amount"] > 0 and e["date"] == pay["date"]]
        payday = {"date": pay["date"], "days": (when - today).days,
                  "amount": _money(sum((e["amount"] for e in same_day), Decimal("0")))}

    bills = [{"label": b["label"], "date": b["date"], "days": b["days"], "amount": _money(b["amount"])}
             for b in _due_soon(user, today, 31)[:3]]

    first = today.replace(day=1)
    last_first = (first - timedelta(days=1)).replace(day=1)
    # Last month up to the same day, so the two compare fairly.
    last_same = min(today.day, (first - timedelta(days=1)).day)
    spent = Expense.objects.filter(user=user, date__gte=first, date__lte=today).aggregate(s=Sum("amount"))["s"] or 0
    before = Expense.objects.filter(user=user, date__gte=last_first,
                                    date__lte=last_first.replace(day=last_same)).aggregate(s=Sum("amount"))["s"] or 0
    return {
        "today": today.isoformat(), "currency": "CAD",
        "balance": {"now": _money(flow["start_balance"]), "source": flow["balance_source"],
                    "lowest": _money(flow["lowest"]), "lowest_date": flow["lowest_date"]},
        "payday": payday,
        "bills": bills,
        "spent": {"month": _money(spent), "last_month_so_far": _money(before)},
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
