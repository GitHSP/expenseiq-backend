"""
Amounts typed in another currency (rupees, say) follow today's rate: the typed
amount stays as it is and its CAD value is worked out again. Recurring items,
debts and unpaid Planner payments move; ticked payments and past spending keep
the rate they had then.

POST /api/fp/refresh-rates/ {"rates": {"INR": 64.6, ...}}  (units per 1 CAD,
the rates the app already shows)
"""
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

CURRENCIES = ("USD", "GBP", "EUR", "AUD", "INR", "AED")
CENT = Decimal("0.01")


def clean_rates(raw):
    out = {}
    if not isinstance(raw, dict):
        return out
    for code in CURRENCIES:
        try:
            v = Decimal(str(raw.get(code)))
        except (InvalidOperation, ValueError, TypeError):
            continue
        if v.is_finite() and Decimal("0.0001") < v < Decimal("100000"):
            out[code] = v
    return out


def _cad(original, rate):
    return (Decimal(original) / rate).quantize(CENT, rounding=ROUND_HALF_UP)


def reconvert(user, rates, today=None):
    """Bring every CAD amount entered in another currency up to these rates.
    Returns how many rows changed."""
    from .models import ChecklistItem, Debt, RecurringItem
    today = today or timezone.localdate()
    changed = 0
    for rec in RecurringItem.objects.filter(user=user, original_currency__in=list(rates), original_amount__isnull=False):
        new = _cad(rec.original_amount, rates[rec.original_currency])
        if new != rec.amount:
            RecurringItem.objects.filter(pk=rec.pk).update(amount=new)
            changed += 1
    for d in Debt.objects.filter(user=user, original_currency__in=list(rates)):
        rate, fields = rates[d.original_currency], {}
        for f in Debt.ORIGINAL_FIELDS:
            orig = getattr(d, f"original_{f}")
            if orig is not None and _cad(orig, rate) != getattr(d, f):
                fields[f] = _cad(orig, rate)
        if fields:
            Debt.objects.filter(pk=d.pk).update(**fields)       # update(): the originals stay as typed
            changed += 1
    items = (ChecklistItem.objects.filter(monthly_plan__user=user, is_completed=False, original_currency__in=list(rates),
                                          original_amount__isnull=False)
             .exclude(monthly_plan__year__lt=today.year)
             .exclude(monthly_plan__year=today.year, monthly_plan__month__lt=today.month))
    for i in items:
        new = _cad(i.original_amount, rates[i.original_currency])
        if new != i.amount:
            ChecklistItem.objects.filter(pk=i.pk).update(amount=new)
            changed += 1
    return changed


class RefreshRatesView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        rates = clean_rates((request.data or {}).get("rates"))
        if not rates:
            return Response({"error": "No usable rates."}, status=400)
        return Response({"changed": reconvert(request.user, rates)})
