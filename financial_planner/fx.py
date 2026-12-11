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


FETCH_URL = "https://open.er-api.com/v6/latest/CAD"
STALE_HOURS = 12


def save_rates(rates, user=None):
    """Keep these rates (units per CAD) as the latest for the user (or the server's)."""
    from .models import ExchangeRate
    for code, v in clean_rates(rates).items():
        ExchangeRate.objects.update_or_create(user=user, code=code, defaults={"per_cad": v})


def _fetch():
    """Today's rates from the internet, tried at most once an hour; saved as the server's."""
    from django.core.cache import cache
    if cache.get("fx_fetch_tried"):
        return
    cache.set("fx_fetch_tried", True, 3600)
    try:
        import json
        from urllib.request import urlopen
        with urlopen(FETCH_URL, timeout=6) as res:
            data = json.loads(res.read().decode("utf-8"))
        if data.get("result") == "success":
            save_rates(data.get("rates") or {})
    except Exception:
        pass


def current_rates(user=None):
    """The one place every part of the app gets exchange rates (units per 1 CAD,
    as floats). Newest of: what this user's app sent, what the server fetched;
    fetched again when they're old; gaps filled from the user's own converted
    amounts. CAD is always 1."""
    from datetime import timedelta
    from .models import ExchangeRate
    rows = ExchangeRate.objects.filter(code__in=CURRENCIES)
    rows = rows.filter(user=user) | rows.filter(user__isnull=True) if user is not None else rows.filter(user__isnull=True)
    newest = max((r.updated_at for r in rows), default=None)
    if newest is None or newest < timezone.now() - timedelta(hours=STALE_HOURS):
        _fetch()
        rows = ExchangeRate.objects.filter(code__in=CURRENCIES)
        rows = rows.filter(user=user) | rows.filter(user__isnull=True) if user is not None else rows.filter(user__isnull=True)
    best = {}
    for r in rows.order_by("updated_at"):
        best[r.code] = float(r.per_cad)                    # later (newer) wins
    if user is not None:
        for code, v in user_rates(user).items():
            best.setdefault(code, float(v))
    best["CAD"] = 1.0
    return best


def user_rates(user):
    """Rates (units per CAD) the user's own amounts were last converted at: an
    amount typed in rupees and its CAD value give the rupee rate. Kept up to
    date by reconvert, so it works when the server can't fetch rates."""
    from .models import Debt, RecurringItem
    out = {}
    for amount, original, code in list(
            RecurringItem.objects.filter(user=user, original_amount__gt=0, amount__gt=0)
            .exclude(original_currency__in=("", "CAD")).order_by("-updated_at")
            .values_list("amount", "original_amount", "original_currency")) + list(
            Debt.objects.filter(user=user, original_minimum_payment__gt=0, minimum_payment__gt=0)
            .exclude(original_currency__in=("", "CAD"))
            .values_list("minimum_payment", "original_minimum_payment", "original_currency")):
        if code not in out:
            out[code] = Decimal(original) / Decimal(amount)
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
        save_rates(rates, request.user)
        return Response({"changed": reconvert(request.user, rates)})


class RatesView(APIView):
    """GET: the rates the server has (the app falls back to these)."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .models import ExchangeRate
        rates = current_rates(request.user)
        newest = (ExchangeRate.objects.filter(user=request.user) | ExchangeRate.objects.filter(user__isnull=True)) \
            .order_by("-updated_at").first()
        return Response({"base": "CAD", "rates": rates,
                         "as_of": newest.updated_at.isoformat() if newest else None})
