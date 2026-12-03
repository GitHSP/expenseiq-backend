"""
Credit score: the scores the user reads in Borrowell (Equifax) and Credit
Karma (TransUnion), and a rough outlook as their card usage comes down.

The bureaus' formulas aren't public, so the outlook is an estimate, not a
prediction. It's built on the one factor the plan changes: revolving
utilization (balances reported / limits). Scores usually step up as usage
drops below 90%, 70%, 50%, 30% and 10%. The point ranges below are
deliberately wide and are shown as a range, never as one number.
Balances reach the bureaus on each statement, so a month's payments show in
the score about a month later.
"""
from datetime import date

from django.conf import settings
from django.db import models

BUREAUS = [("equifax", "Equifax (Borrowell)"), ("transunion", "TransUnion (Credit Karma)")]

# Usage bands (lower bound %) and the rough points gained compared with 90%+.
BANDS = [(90, (0, 0)), (70, (10, 25)), (50, (20, 45)), (30, (35, 65)), (10, (50, 85)), (0, (60, 100))]


class CreditScore(models.Model):
    user   = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="credit_scores")
    bureau = models.CharField(max_length=12, choices=BUREAUS)
    score  = models.PositiveSmallIntegerField()
    as_of  = models.DateField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-as_of", "-id"]


def band(usage):
    """Index into BANDS for a usage %, 0 = 90% and over."""
    for i, (floor, _) in enumerate(BANDS):
        if usage >= floor:
            return i
    return len(BANDS) - 1


def _next_month(key):
    y, m = int(key[:4]), int(key[5:7])
    return f"{y + (m == 12)}-{1 if m == 12 else m + 1:02d}"


def outlook(score, usage_now, path):
    """`path`: [(month "YYYY-MM", usage % at the end of that month)]. The
    month the usage band improves, and the score range about a month later."""
    start = band(usage_now)
    lo0, hi0 = BANDS[start][1]
    rows, seen = [], start
    for month, usage in path:
        b = band(usage)
        if b <= seen:
            continue
        seen = b
        lo, hi = BANDS[b][1]
        rows.append({"month": month, "shows_in": _next_month(month), "usage": usage,
                     "under": BANDS[b - 1][0] if b else None,
                     "score_low": min(score + lo - lo0, 900), "score_high": min(score + hi - hi0, 900)})
    return rows


def summary(user, today=None):
    from django.utils import timezone
    from .usage_plan import UsageTarget, card_status, month_by_month
    from .models import Debt
    today = today or timezone.localdate()
    status = card_status(user, today)
    usage = status.get("usage_percent")
    cards = [c for c in status["cards"] if c["usage_percent"] is not None]
    path = []
    if usage is not None:
        limited = [d for d in Debt.objects.filter(user=user, debt_type="credit_card", is_active=True) if d.credit_limit]
        plan = list(UsageTarget.objects.filter(user=user, month__gte=date(today.year, today.month, 1)))
        path = [(r["month"], r["usage_after"]) for r in month_by_month(limited, plan, today)]
    out = {"usage_percent": usage, "cards_over_90": [c["name"] for c in cards if c["usage_percent"] >= 90],
           "bureaus": [], "has_plan": bool(path)}
    for key, label in BUREAUS:
        history = list(CreditScore.objects.filter(user=user, bureau=key)[:12])
        if not history:
            continue
        latest = history[0]
        out["bureaus"].append({
            "bureau": key, "label": label, "score": latest.score, "as_of": latest.as_of.isoformat(), "id": latest.id,
            "change": latest.score - history[1].score if len(history) > 1 else None,
            "history": [{"id": h.id, "score": h.score, "as_of": h.as_of.isoformat()} for h in reversed(history)],
            "outlook": outlook(latest.score, usage, path) if usage is not None else [],
        })
    return out
