"""
Fund screener: the funds and stocks the user is looking at (a watchlist they fill
themselves), with figures worked out from each one's weekly prices: returns, how much
it swings, its worst drop, and a risk level measured from those swings.

Past data only, never advice: the app doesn't pick funds or say what to buy.

Prices come from Alpha Vantage, fetched by a GitHub Actions job (.github/workflows/
fund-prices.yml), since the server's free PythonAnywhere plan can't reach it. The job
asks GET /api/fp/funds/feed/ which symbols are due, fetches them, and POSTs each one
back. Both need the X-Deploy-Key header (DEPLOY_KEY, as the deploy job).
"""
import math
import re
from datetime import date, timedelta
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

# Typical yearly swings (standard deviation of weekly returns, yearly): under LOW is low
# risk, over HIGH is high. Broad bond funds tend to sit under 8%, broad stock funds 12-18%.
LOW, HIGH = 8.0, 15.0
DUE_AFTER = timedelta(days=6)          # prices are weekly: fetch again after this
MAX_PER_RUN = 20                       # the free key allows 25 requests a day
SYMBOL_RE = re.compile(r"^[A-Za-z0-9.\-]{1,20}$")


class WatchFund(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="watch_funds")
    symbol = models.CharField(max_length=20)                 # Alpha Vantage's, e.g. XEQT.TRT
    name = models.CharField(max_length=120, blank=True, default="")
    currency = models.CharField(max_length=3, blank=True, default="")
    fee = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)   # MER %, typed in
    note = models.CharField(max_length=200, blank=True, default="")
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("user", "symbol")
        ordering = ["symbol"]


class FundPrices(models.Model):
    """Weekly closes for a symbol, shared by everyone watching it (prices aren't personal)."""
    symbol = models.CharField(max_length=20, unique=True)
    name = models.CharField(max_length=120, blank=True, default="")
    currency = models.CharField(max_length=3, blank=True, default="")
    weekly = models.JSONField(default=dict)                  # {"2026-12-11": 43.37, ...}
    adjusted = models.BooleanField(default=False)            # dividends included in the closes
    dividends = models.JSONField(default=dict, blank=True)   # {"2026-11-28": 0.18, ...} payouts per unit
    last_close = models.FloatField(null=True, blank=True)    # the latest close, not adjusted
    fetched_at = models.DateTimeField(null=True, blank=True)
    error = models.CharField(max_length=200, blank=True, default="")


# ── figures ──

def _closes(prices):
    return sorted((date.fromisoformat(k), float(v)) for k, v in (prices.weekly or {}).items() if float(v) > 0)


def _back(closes, years):
    """The close about `years` ago (the last one on or before that date), or None if
    the history doesn't go back that far."""
    when = closes[-1][0] - timedelta(days=round(365.25 * years))
    before = [c for c in closes if c[0] <= when]
    return before[-1] if before and (when - before[-1][0]).days <= 10 else None


def figures(prices):
    """Latest price, returns (1 year; 3 and 5 years a year), yearly swings, worst drop
    and risk level, from up to 5 years of weekly closes. None without enough data."""
    closes = _closes(prices) if prices else []
    if len(closes) < 27:                                       # half a year at least
        return None
    last_date, last = closes[-1]
    out = {"price": round(last, 4), "as_of": last_date.isoformat(), "weeks": len(closes)}
    for years, key in ((1, "return_1y"), (3, "return_3y"), (5, "return_5y")):
        then = _back(closes, years)
        out[key] = round(((last / then[1]) ** (1 / years) - 1) * 100, 1) if then else None
    window = [c for c in closes if c[0] >= last_date - timedelta(days=round(365.25 * 5))]
    rets = [b[1] / a[1] - 1 for a, b in zip(window, window[1:])]
    mean = sum(rets) / len(rets)
    swings = math.sqrt(sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)) * math.sqrt(52) * 100
    peak, worst, worst_at = window[0][1], 0.0, None
    for d, v in window:
        peak = max(peak, v)
        drop = (v / peak - 1) * 100
        if drop < worst:
            worst, worst_at = drop, d
    out.update({"swings": round(swings, 1), "worst_drop": round(worst, 1),
                "worst_drop_date": worst_at.isoformat() if worst_at else None,
                "years_measured": round((last_date - window[0][0]).days / 365.25, 1),
                "risk": "low" if swings < LOW else "high" if swings > HIGH else "medium"})
    out.update(payout_yield(prices, last_date))
    return out


def payout_yield(prices, last_date):
    """What the fund paid out over the last year as % of its price, and for a monthly
    payer (a savings ETF) the latest payout as a yearly rate: close to its current rate."""
    price = prices.last_close or None
    divs = sorted((date.fromisoformat(k), float(v)) for k, v in (prices.dividends or {}).items() if float(v) > 0)
    year = [d for d in divs if d[0] > last_date - timedelta(days=365)]
    if not price or not year:
        return {"yield_12m": None, "yield_recent": None}
    out = {"yield_12m": round(sum(v for _, v in year) / price * 100, 2), "yield_recent": None}
    if len(year) >= 10:                                       # pays monthly
        out["yield_recent"] = round(year[-1][1] * 12 / price * 100, 2)
    return out


def holdings_figures(holdings, value_now=None):
    """An investment account's holdings ([{symbol, target}]) with each fund's figures,
    the dollars in each at its target % of the value, and the target-weighted averages."""
    holdings = [h for h in (holdings or []) if h.get("symbol")]
    prices = {p.symbol: p for p in FundPrices.objects.filter(symbol__in=[h["symbol"] for h in holdings])}
    rows, weighted = [], {"return_1y": [0.0, 0.0], "yield": [0.0, 0.0], "swings": [0.0, 0.0]}
    for h in holdings:
        p = prices.get(h["symbol"])
        fig = figures(p) if p else None
        target = float(h.get("target") or 0)
        rows.append({"symbol": h["symbol"], "target": target, "name": p.name if p else "",
                     "amount": round(float(value_now) * target / 100, 2) if value_now is not None else None,
                     "fetched_at": p.fetched_at.isoformat() if p and p.fetched_at else None,
                     "error": p.error if p else "", "figures": fig})
        if fig:
            for key, v in (("return_1y", fig.get("return_1y")), ("swings", fig.get("swings")),
                           ("yield", fig.get("yield_recent") if fig.get("yield_recent") is not None else fig.get("yield_12m"))):
                if v is not None:
                    weighted[key][0] += v * target
                    weighted[key][1] += target
    avg = {k: round(s / w, 2) if w else None for k, (s, w) in weighted.items()}
    return {"rows": rows, "total_target": round(sum(r["target"] for r in rows), 1), "average": avg,
            "note": "Past prices only, not investment advice."}


def held_symbols():
    """Symbols in active investment accounts' holdings: the price job fetches these too."""
    from .models import Investment
    out = set()
    for hs in Investment.objects.filter(kind="portfolio", is_active=True).values_list("holdings", flat=True):
        out.update(h.get("symbol") for h in hs or [] if h.get("symbol"))
    return out


def fund_row(f, prices):
    return {"id": f.id, "symbol": f.symbol, "name": f.name or (prices.name if prices else ""),
            "currency": f.currency or (prices.currency if prices else ""),
            "fee": str(f.fee) if f.fee is not None else None, "note": f.note,
            "fetched_at": prices.fetched_at.isoformat() if prices and prices.fetched_at else None,
            "adjusted": bool(prices and prices.adjusted),
            "error": prices.error if prices else "",
            "figures": figures(prices)}


def watchlist(user):
    funds = list(WatchFund.objects.filter(user=user))
    prices = {p.symbol: p for p in FundPrices.objects.filter(symbol__in=[f.symbol for f in funds])}
    return {"funds": [fund_row(f, prices.get(f.symbol)) for f in funds],
            "levels": {"low": LOW, "high": HIGH},
            "note": "Past prices only, not investment advice. Past returns don't predict future ones."}


# ── the user's views ──

class FundsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(watchlist(request.user))

    def post(self, request):
        symbol = str(request.data.get("symbol", "")).strip().upper()
        if not SYMBOL_RE.match(symbol):
            return Response({"detail": "Enter a symbol like XEQT.TRT (Toronto) or VTI (US)."}, status=status.HTTP_400_BAD_REQUEST)
        fee = _fee(request.data.get("fee"))
        if fee is False:
            return Response({"detail": "The fee is a percentage like 0.20."}, status=status.HTTP_400_BAD_REQUEST)
        f, created = WatchFund.objects.get_or_create(user=request.user, symbol=symbol)
        if fee is not None:
            f.fee = fee
        f.note = str(request.data.get("note", f.note))[:200]
        f.save()
        FundPrices.objects.get_or_create(symbol=symbol)           # so the next job run fetches it
        return Response(watchlist(request.user), status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


class FundDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def patch(self, request, pk):
        f = WatchFund.objects.filter(user=request.user, pk=pk).first()
        if f is None:
            return Response(status=status.HTTP_404_NOT_FOUND)
        if "fee" in request.data:
            fee = _fee(request.data.get("fee"))
            if fee is False:
                return Response({"detail": "The fee is a percentage like 0.20."}, status=status.HTTP_400_BAD_REQUEST)
            f.fee = fee
        if "note" in request.data:
            f.note = str(request.data.get("note") or "")[:200]
        f.save()
        return Response(watchlist(request.user))

    def delete(self, request, pk):
        WatchFund.objects.filter(user=request.user, pk=pk).delete()
        return Response(watchlist(request.user))


def _is_date(k):
    try:
        date.fromisoformat(k)
        return True
    except (TypeError, ValueError):
        return False


def _float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _fee(value):
    """None (not given), a Decimal 0-10, or False (not a fee)."""
    if value in (None, ""):
        return None
    try:
        fee = Decimal(str(value)).quantize(Decimal("0.01"))
    except Exception:
        return False
    return fee if Decimal("0") <= fee <= Decimal("10") else False


# ── the GitHub job ──

class FundFeedView(APIView):
    """GET: the symbols due a fetch (never fetched, or a week old). POST: one symbol's
    weekly closes. Needs X-Deploy-Key; 404 without it, as if it weren't there."""
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        from .deploy_views import _allowed
        if not _allowed(request):
            return Response(status=status.HTTP_404_NOT_FOUND)
        watched = set(WatchFund.objects.values_list("symbol", flat=True)) | held_symbols()
        now = timezone.now()
        due = [p for p in FundPrices.objects.filter(symbol__in=watched)
               if p.fetched_at is None or now - p.fetched_at >= DUE_AFTER]
        due.sort(key=lambda p: p.fetched_at or now - timedelta(days=3650))
        return Response({"due": [{"symbol": p.symbol, "need_name": not p.name} for p in due[:MAX_PER_RUN]]})

    def post(self, request):
        from .deploy_views import _allowed
        if not _allowed(request):
            return Response(status=status.HTTP_404_NOT_FOUND)
        symbol = str(request.data.get("symbol", "")).strip().upper()
        p = FundPrices.objects.filter(symbol=symbol).first()
        if p is None:
            return Response(status=status.HTTP_404_NOT_FOUND)
        error = str(request.data.get("error") or "")[:200]
        weekly = request.data.get("weekly") or {}
        clean = {}
        for k, v in weekly.items() if isinstance(weekly, dict) else []:
            try:
                date.fromisoformat(k)
                if float(v) > 0:
                    clean[k] = round(float(v), 4)
            except (TypeError, ValueError):
                continue
        if clean:
            p.weekly, p.adjusted, p.error = clean, bool(request.data.get("adjusted")), ""
            divs = request.data.get("dividends") or {}
            p.dividends = {k: round(float(v), 6) for k, v in (divs.items() if isinstance(divs, dict) else [])
                           if _is_date(k) and _float(v) > 0}
            p.last_close = _float(request.data.get("last_close")) or None
        elif error:
            p.error = error
        for field in ("name", "currency"):
            value = str(request.data.get(field) or "").strip()
            if value:
                setattr(p, field, value[:120 if field == "name" else 3])
        p.fetched_at = timezone.now()
        p.save()
        return Response({"ok": True, "weeks": len(p.weekly or {})})
