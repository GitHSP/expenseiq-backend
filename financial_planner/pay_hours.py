"""
Hourly pay: three ways to look at income.

  planned   the usual pay typed on the recurring income (or its average): as always
  expected  worked out from the hours typed in for each week
  actual    what arrived, from the uploaded statements

The user picks whether the Planner runs on planned or expected (HourlyPay.source).
With "expected", services._planned_items uses pay_for() for each payday, so the
checklist, cash flow, safe to spend, Upcoming, Forecast and Aurora all follow. A week
with no hours typed in counts at the usual pay. The recurring item is never changed.
"""
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db import models, transaction
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

WEEKS = {"weekly": 1, "biweekly": 2}
CENT = Decimal("0.01")
OVERTIME = Decimal("1.5")
NEAR = 3                   # days a week may shift (a payday moved by a holiday) and still be the same week
PAST_MONTHS = 4
MAX_HOURS = 120


class HourlyPay(models.Model):
    """How one weekly or every-2-weeks income is worked out from hours."""
    SOURCES = [("planned", "Planned"), ("expected", "Expected")]
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="hourly_pays")
    recurring_item = models.OneToOneField("RecurringItem", on_delete=models.CASCADE, related_name="hourly_pay")
    net_per_hour = models.DecimalField(max_digits=8, decimal_places=4)          # take-home, after tax
    pay_delay_days = models.PositiveSmallIntegerField(default=0)                # last day worked -> payday
    overtime_after = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)   # hours a week
    source = models.CharField(max_length=10, choices=SOURCES, default="planned")
    updated_at = models.DateTimeField(auto_now=True)


class PayWeek(models.Model):
    """Hours worked (or going to be) in one week of a pay period."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="pay_weeks")
    recurring_item = models.ForeignKey("RecurringItem", on_delete=models.CASCADE, related_name="pay_weeks")
    week_start = models.DateField()
    hours = models.DecimalField(max_digits=5, decimal_places=2)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ["recurring_item", "week_start"]
        ordering = ["week_start"]


def load(user, expected_only=False):
    """{recurring item id: (HourlyPay, {week start: hours})}"""
    from .once import once
    return once(("hours", user.pk, expected_only), lambda: _load(user, expected_only))


def _load(user, expected_only):
    rows = HourlyPay.objects.filter(user=user)
    if expected_only:
        rows = rows.filter(source="expected")
    out = {h.recurring_item_id: (h, {}) for h in rows}
    if out:
        for w in PayWeek.objects.filter(user=user, recurring_item__in=list(out)):
            out[w.recurring_item_id][1][w.week_start] = w.hours
    return out


def week_starts(rec, setup, payday):
    """The weeks a payday pays for, oldest first."""
    last = payday - timedelta(days=setup.pay_delay_days if setup else 0)
    n = WEEKS[rec.frequency]
    return [last - timedelta(days=7 * k - 1) for k in range(n, 0, -1)]


def _hours(weeks, start):
    near = [d for d in weeks if abs((d - start).days) <= NEAR]
    return weeks[min(near, key=lambda d: abs((d - start).days))] if near else None


def week_pay(setup, hours):
    extra = max(hours - setup.overtime_after, Decimal("0")) if setup.overtime_after is not None else Decimal("0")
    return (hours - extra + extra * OVERTIME) * setup.net_per_hour


def pay_for(rec, setup, weeks, payday):
    """{"amount", "weeks": [{start, end, hours, amount}], "entered"} for one payday.
    A week with no hours typed in counts at the usual pay."""
    usual = rec.amount / WEEKS[rec.frequency]
    rows = []
    for start in week_starts(rec, setup, payday):
        h = _hours(weeks, start)
        rows.append({"start": start, "end": start + timedelta(days=6), "hours": h,
                     "amount": usual if h is None else week_pay(setup, h)})
    return {"amount": sum((r["amount"] for r in rows), Decimal("0")).quantize(CENT), "weeks": rows,
            "entered": sum(1 for r in rows if r["hours"] is not None)}


def pays_in(rec, year, month, hourly=None):
    """[(payday, amount)] of a weekly or every-2-weeks income that month. hourly: (HourlyPay,
    weeks) to work it out from the hours, None for the usual pay."""
    from .services import paydays, recurring_end
    ends = recurring_end(rec)
    out = []
    for d in paydays(rec, year, month):
        if ends and d > ends:
            continue
        p = pay_for(rec, *hourly, d) if hourly else None
        out.append((d, p["amount"] if p and p["entered"] else rec.amount))
    return out


def _add(y, m, n):
    k = y * 12 + m - 1 + n
    return k // 12, k % 12 + 1


def _comes(rec, year, month):
    """Does an income that isn't weekly or every 2 weeks come that month?"""
    from .models import RecurringItem
    from .services import recurring_end
    ends = recurring_end(rec)
    if ends and (year, month) > (ends.year, ends.month):
        return False
    step = RecurringItem.MONTH_STEP.get(rec.frequency)
    if step:
        a = rec.anchor_date
        gap = (year - a.year) * 12 + month - a.month if a else -1
        if gap < 0 or gap % step:
            return False
    return True


def _month_income(user, year, month, hourly):
    """(planned, expected or None) income of every source that month."""
    from .models import RecurringItem
    planned, expected, any_hours = Decimal("0"), Decimal("0"), False
    for rec in RecurringItem.objects.filter(user=user, is_active=True, category="income").prefetch_related("investments"):
        if rec.frequency in WEEKS:
            usual = pays_in(rec, year, month)
            mine = pays_in(rec, year, month, hourly[rec.id]) if rec.id in hourly else usual
            planned += sum((a for _, a in usual), Decimal("0"))
            expected += sum((a for _, a in mine), Decimal("0"))
            if rec.id in hourly:
                any_hours = any_hours or any(pay_for(rec, *hourly[rec.id], d)["entered"] for d, _ in usual)
            continue
        if not _comes(rec, year, month):
            continue
        planned += rec.amount
        expected += rec.amount
    return planned.quantize(CENT), expected.quantize(CENT) if any_hours else None


def _actual(user, year, month, today):
    """(income on the uploaded statements or None, is the month only partly uploaded)."""
    from calendar import monthrange
    from assistant.advisor import _month_figures
    from expenses.models import Statement
    from .outlook import last_full_month
    if (year, month) > (today.year, today.month) or not Statement.objects.filter(
            user=user, period_start__lte=date(year, month, monthrange(year, month)[1]),
            period_end__gte=date(year, month, 1)).exists():
        return None, False
    ym = f"{year}-{month:02d}"
    full = last_full_month(user, today)
    return Decimal(str(_month_figures(user, ym)["income"])).quantize(CENT), not full or ym > full


def _deposit(user, rec, payday, taken):
    """The statement deposit for a past payday (needs the words the bank prints)."""
    from django.db.models import Q
    from expenses.models import StatementTransaction
    words = rec.average_from.strip()
    if not words:
        return None
    lines = StatementTransaction.objects.filter(
        user=user, amount__gt=0, date__gte=payday - timedelta(days=NEAR), date__lte=payday + timedelta(days=NEAR)).filter(
        Q(description__icontains=words) | Q(title__icontains=words)).exclude(kind="not_income")
    for line in sorted(lines, key=lambda t: (abs((t.date - payday).days), t.id)):
        if line.id not in taken:
            taken.add(line.id)
            return line.amount
    return None


def still_expected(user, year, month, today):
    """Pay for a month that isn't in Glacier as income yet: [{label, date, amount, from_hours,
    hours, past}]. From the hours typed in (whichever income the Planner runs on), else the
    usual pay. Left out once it's in the income list, or once the statement for that day is
    uploaded (the statement says what really came)."""
    from calendar import monthrange
    from collections import defaultdict
    from django.db.models import Count, Q
    from expenses.models import Income, Statement, StatementTransaction
    from .models import RecurringItem
    first, last = date(year, month, 1), date(year, month, monthrange(year, month)[1])
    hourly = load(user)
    incomes = list(Income.objects.filter(user=user, date__gte=first - timedelta(days=NEAR),
                                         date__lte=last + timedelta(days=NEAR)))
    # Only the account a pay lands in can say it didn't come: where its name was seen before,
    # else the one most income goes to. (A card's or savings statement says nothing about it.)
    seen = StatementTransaction.objects.filter(user=user, amount__gt=0).exclude(account__kind="credit_card")
    main = seen.filter(kind="income").values("account").annotate(n=Count("id")).order_by("-n", "account").first()
    periods = defaultdict(list)
    for acc, a, b in Statement.objects.filter(user=user, period_start__lte=last, period_end__gte=first).values_list(
            "account", "period_start", "period_end"):
        periods[acc].append((a, b))

    def covered(words, day):
        accounts = set(seen.filter(Q(description__icontains=words) | Q(title__icontains=words))
                       .values_list("account", flat=True)) if words else set()
        accounts = accounts or ({main["account"]} if main else set())
        return any(a <= day <= b for acc in accounts for a, b in periods.get(acc, []))

    rows = []
    for rec in RecurringItem.objects.filter(user=user, is_active=True, category="income").prefetch_related("investments"):
        if rec.frequency in WEEKS:
            for d, amount in pays_in(rec, year, month, hourly.get(rec.id)):
                p = pay_for(rec, *hourly[rec.id], d) if rec.id in hourly else None
                rows.append((rec, d, amount, p if p and p["entered"] else None))
        elif _comes(rec, year, month):
            rows.append((rec, date(year, month, min(rec.due_day, last.day)) if rec.due_day else None, rec.amount, None))
    taken, out = set(), []
    for rec, d, amount, p in sorted(rows, key=lambda r: (r[1] or last, r[0].label)):
        words = rec.average_from.strip().lower()
        lo, hi = (d - timedelta(days=NEAR), d + timedelta(days=NEAR)) if d else (first, last)
        near = [i for i in incomes if i.id not in taken and lo <= i.date <= hi]
        # Its name on the statement, else about the same amount.
        got = next((i for i in near if words and words in f"{i.title} {i.notes}".lower()), None) or next(
            (i for i in near if amount * Decimal("0.6") <= i.amount <= amount * Decimal("1.4")), None)
        if got:
            taken.add(got.id)
            continue
        if amount <= 0 or covered(words, d or last):
            continue
        hours = [w["hours"] for w in p["weeks"] if w["hours"] is not None] if p else []
        out.append({"label": rec.label, "date": d.isoformat() if d else None, "amount": str(amount),
                    "from_hours": bool(p), "hours": str(sum(hours)) if p else None,
                    "all_entered": bool(p) and len(hours) == len(p["weeks"]), "past": bool(d and d < today)})
    return out


def _shift_hours(shifts, start):
    """Hours of shifts saved in My day for those 7 days (None unless those weeks were set).
    shifts: {monday: days}, as My day's WorkWeek keeps them."""
    total = 0
    for k in range(7):
        d = start + timedelta(days=k)
        days = shifts.get(d - timedelta(days=d.weekday()))
        if days is None:
            return None
        for a, b in days.get(str(d.weekday())) or []:
            (h1, m1), (h2, m2) = (map(int, a.split(":")), map(int, b.split(":")))
            total += (h2 * 60 + m2 - h1 * 60 - m1) % 1440           # an earlier end is after midnight
    return round(total / 60, 2)


def overview(user, today):
    from .away import booked
    from .day_models import WorkWeek
    from .models import RecurringItem
    from .services import paydays, preview_next_month, recurring_end
    s = lambda v: None if v is None else str(v)
    hourly = load(user)
    shifts = dict(WorkWeek.objects.filter(user=user).values_list("week_start", "days"))
    items = []
    recs = RecurringItem.objects.filter(user=user, is_active=True, category="income", frequency__in=list(WEEKS),
                                        anchor_date__isnull=False).prefetch_related("investments").order_by("-amount", "id")
    for rec in recs:
        setup, weeks = hourly.get(rec.id, (None, {}))
        ends = recurring_end(rec)
        y, m = _add(today.year, today.month, -2)
        days = [d for n in range(6) for d in paydays(rec, *_add(y, m, n)) if not (ends and d > ends)]
        n = WEEKS[rec.frequency]
        shown = [d for d in days if d < today][-(4 // n):] + [d for d in days if d >= today][:8 // n]
        trips = booked(user, today, shown[-1]) if shown else []
        taken, pays = set(), []
        for d in shown:
            if setup:
                p = pay_for(rec, setup, weeks, d)
            else:
                p = {"amount": rec.amount, "entered": 0,
                     "weeks": [{"start": w, "end": w + timedelta(days=6), "hours": None} for w in week_starts(rec, None, d)]}
            pays.append({
                "payday": d.isoformat(), "past": d < today, "planned": str(rec.amount),
                "expected": str(p["amount"]) if p["entered"] else None, "all_entered": p["entered"] == n,
                "actual": s(_deposit(user, rec, d, taken)) if d <= today else None,
                "weeks": [{"start": w["start"].isoformat(), "end": w["end"].isoformat(), "hours": s(w["hours"]),
                           "my_day_hours": _shift_hours(shifts, w["start"]),
                           "away": any(t[0] <= w["end"] and t[1] >= w["start"] for t in trips)} for w in p["weeks"]],
            })
        items.append({
            "id": rec.id, "label": rec.label, "frequency": rec.frequency, "usual": str(rec.amount),
            "average_from": rec.average_from,
            "setup": {"net_per_hour": str(setup.net_per_hour),
                      "pay_delay_days": setup.pay_delay_days, "overtime_after": s(setup.overtime_after),
                      "source": setup.source} if setup else None,
            "pays": pays,
        })

    months = []
    for n in range(-PAST_MONTHS, 2):
        yy, mm = _add(today.year, today.month, n)
        planned, expected = _month_income(user, yy, mm, hourly)
        actual, partial = _actual(user, yy, mm, today)
        if n < 0 and actual is None and expected is None:
            continue
        months.append({"month": f"{yy}-{mm:02d}", "when": "past" if n < 0 else "this" if n == 0 else "next",
                       "planned": str(planned), "expected": s(expected), "actual": s(actual), "partial": partial})

    # Next month's plan, on the source chosen now: what's left after payments and extras.
    nxt = preview_next_month(user, today)
    left = nxt["left_over"] - nxt["extra"]
    return {"today": today.isoformat(), "items": items, "months": months,
            "next_month": {"month": f"{nxt['year']}-{nxt['month']:02d}", "income": str(nxt["income_total"]),
                           "payments": str(nxt["payments_total"]), "extra": str(nxt["extra"]), "extra_to": nxt["extra_to"],
                           "left": str(left)}}


class Bad(Exception):
    pass


def _number(v, name, low, high):
    try:
        n = Decimal(str(v))
    except InvalidOperation:
        raise Bad(f"{name} must be a number.")
    if not n.is_finite() or not low <= n <= high:
        raise Bad(f"{name} must be between {low} and {high}.")
    return n


def save(user, item_id, setup=None, weeks=None, source=None):
    """Save an income's hourly setup, its weeks' hours ({week start: hours or None to
    clear}) and which income the Planner uses. Raises Bad."""
    from .models import RecurringItem
    from .services import sync_current_month
    rec = RecurringItem.objects.filter(user=user, pk=item_id, category="income", frequency__in=list(WEEKS)).first() \
        if isinstance(item_id, int) else None
    if rec is None:
        raise Bad("Pick an income that's paid weekly or every 2 weeks.")
    with transaction.atomic():
        row = HourlyPay.objects.filter(recurring_item=rec).first()
        if setup is not None:
            if not isinstance(setup, dict):
                raise Bad("setup must be an object.")
            ot = setup.get("overtime_after")
            row = row or HourlyPay(user=user, recurring_item=rec)
            row.net_per_hour = _number(setup.get("net_per_hour"), "Take-home per hour", 1, 1000).quantize(Decimal("0.0001"))
            row.pay_delay_days = int(_number(setup.get("pay_delay_days") or 0, "Days between the last day worked and payday", 0, 31))
            row.overtime_after = None if ot in (None, "") else _number(ot, "Overtime after", 1, MAX_HOURS)
        if row is None:
            raise Bad("Set your take-home pay per hour first.")
        if source is not None:
            if source not in dict(HourlyPay.SOURCES):
                raise Bad("source must be planned or expected.")
            row.source = source
        row.save()
        if weeks is not None and not isinstance(weeks, dict):
            raise Bad("weeks must be an object.")
        for start, hours in (weeks or {}).items():
            try:
                start = date.fromisoformat(str(start))
            except ValueError:
                raise Bad("A week must be a date like 2027-01-04.")
            hours = None if hours in (None, "") else _number(hours, "Hours in a week", 0, MAX_HOURS).quantize(CENT)
            PayWeek.objects.filter(recurring_item=rec, week_start__gte=start - timedelta(days=NEAR),
                                   week_start__lte=start + timedelta(days=NEAR)).delete()
            if hours is not None:
                PayWeek.objects.create(user=user, recurring_item=rec, week_start=start, hours=hours)
    sync_current_month(user)
    return row


class PayHoursView(APIView):
    """GET /api/fp/pay-hours/: planned, expected and actual income.
    PUT {item, setup?: {net_per_hour, pay_delay_days, overtime_after}, weeks?: {date: hours}, source?}."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .day_views import local_now
        return Response(overview(request.user, local_now(request.user).date()))

    def put(self, request):
        d = request.data
        try:
            save(request.user, d.get("item"), d.get("setup"), d.get("weeks"), d.get("source"))
        except Bad as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return self.get(request)


class ExpectedIncomeView(APIView):
    """GET /api/fp/expected-income/?month=2026-12: that month's pay that isn't in Glacier yet."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .day_views import local_now
        today = local_now(request.user).date()
        try:
            first = date.fromisoformat(f"{request.query_params.get('month') or today.strftime('%Y-%m')}-01")
        except ValueError:
            return Response({"error": "month must look like 2027-01."}, status=status.HTTP_400_BAD_REQUEST)
        rows = still_expected(request.user, first.year, first.month, today)
        return Response({"month": first.strftime("%Y-%m"), "items": rows,
                         "total": str(sum((Decimal(r["amount"]) for r in rows), Decimal("0.00")))})
