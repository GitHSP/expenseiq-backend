"""
The 8-week plan (My day): a daily checklist, gym and practice counts for the
week, the phase the user is in, a Sunday check-in with a trend, a streak, and
a review at the end. Private: shown only on the My day page, never in emails,
the phone widget or Aurora. Gym days are a time goal, so the day planner gives
them a slot around work.

GET    /api/fp/well/            the card
POST   /api/fp/well/            {start_date, gym_days: [0..6]} start (or restart) the plan
DELETE /api/fp/well/            end it
POST   /api/fp/well/tick/       {item, done, date?}
PUT    /api/fp/well/checkin/    {control, stress, minutes?, drinks?, week_start?}
"""
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db import models
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

WEEKS = 8
DAILY = [
    ("pelvic", "Pelvic floor", "3 × 10 holds of 5 s, then fully relax"),
    ("breathing", "Breathing", "5 min: 4 s in, 6 s out"),
    ("water", "Water", "plenty, more on long shifts"),
    ("sleep", "Sleep on time", "same time as your shifts allow"),
    ("smoke_free", "Smoke-free", "no smoking or vaping"),
]
DAILY_KEYS = [k for k, _, _ in DAILY]
WEEKLY = ("gym", "practice")
PRACTICE_TARGET = 3
PHASES = [
    (1, 2, "Reset", "Get the daily habits going. Gym 3–4 times a week, cardio and strength. "
                    "Add greens, beets, fish, nuts, eggs and pumpkin seeds."),
    (3, 4, "Train control", "Practice 3–4 times a week, about 15 minutes, stopping completely each time."),
    (5, 6, "Build the skill", "Slow down instead of stopping: relax the pelvic floor, breathe, "
                              "stay near the peak without going over."),
    (7, 8, "Put it together", "Before: hygiene, a light meal, no alcohol, breathing. During: pace changes "
                              "and breathing. After: talk about what felt good."),
]


class WellPlan(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="well_plan")
    start_date = models.DateField()
    gym_goal = models.ForeignKey("financial_planner.TimeGoal", on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)


class WellDay(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="well_days")
    date = models.DateField()
    done = models.JSONField(default=list)                     # keys from DAILY and WEEKLY

    class Meta:
        unique_together = ["user", "date"]


class WellCheckin(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="well_checkins")
    week_start = models.DateField()                           # a Monday; the week before the plan = starting point
    control = models.PositiveSmallIntegerField()              # 0-10
    stress = models.PositiveSmallIntegerField()               # 0-10
    minutes = models.DecimalField(max_digits=5, decimal_places=1, null=True, blank=True)
    drinks = models.PositiveSmallIntegerField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ["user", "week_start"]
        ordering = ["week_start"]


def _monday(d):
    return d - timedelta(days=d.weekday())


def week_of(plan, d):
    """1..8 during the plan, 0 before it starts, 9+ after."""
    if d < plan.start_date:
        return 0
    return (d - plan.start_date).days // 7 + 1


def phase_for(week):
    for a, b, name, what in PHASES:
        if a <= week <= b:
            return {"weeks": f"{a}–{b}", "name": name, "what": what}
    return None


def _done_on(user, d, rows=None):
    from .day_models import SmokeLog
    row = (rows or {}).get(d) if rows is not None else WellDay.objects.filter(user=user, date=d).first()
    done = set(row.done if row else [])
    smoke = SmokeLog.objects.filter(user=user, date=d).first()
    done.discard("smoke_free")
    if smoke and not smoke.smoked:
        done.add("smoke_free")
    return done, (smoke.smoked if smoke else None)


def _gym_days(user, plan, start, end):
    """Dates with gym done: ticked on the card, or the planner's gym slot ticked."""
    from .day_models import Slot
    days = {r.date for r in WellDay.objects.filter(user=user, date__gte=start, date__lte=end) if "gym" in r.done}
    if plan.gym_goal_id:
        days |= set(Slot.objects.filter(plan__user=user, goal_id=plan.gym_goal_id, done=True,
                                        plan__date__gte=start, plan__date__lte=end).values_list("plan__date", flat=True))
    return days


def _streak(user, today):
    rows = {r.date: r for r in WellDay.objects.filter(user=user, date__gte=today - timedelta(days=120))}
    n, d = 0, today
    if not set(DAILY_KEYS) <= _done_on(user, d, rows)[0]:
        d -= timedelta(days=1)                                # today isn't over yet
    while set(DAILY_KEYS) <= _done_on(user, d, rows)[0]:
        n += 1
        d -= timedelta(days=1)
    return n


def card(user, today):
    plan = WellPlan.objects.filter(user=user).first()
    if not plan:
        return {"plan": None}
    week = week_of(plan, today)
    done, smoked = _done_on(user, today)
    wk = _monday(today)
    gym_days = plan.gym_goal.weekdays if plan.gym_goal and plan.gym_goal.weekdays else []
    practice_on = week >= 3
    practice = [r for r in WellDay.objects.filter(user=user, date__gte=wk, date__lte=wk + timedelta(days=6)) if "practice" in r.done]
    checkins = [{"week_start": c.week_start.isoformat(), "week": max(week_of(plan, c.week_start), 0),
                 "control": c.control, "stress": c.stress,
                 "minutes": float(c.minutes) if c.minutes is not None else None, "drinks": c.drinks}
                for c in WellCheckin.objects.filter(user=user)]
    # Sundays check in for the week ending; before the plan, this week is the starting point.
    this_checkin_week = _monday(today) if today.weekday() == 6 or today < plan.start_date else _monday(today) - timedelta(days=7)
    review = None
    if week > WEEKS or (week == WEEKS and today.weekday() == 6):
        first, last = (checkins[0], checkins[-1]) if len(checkins) >= 2 else (None, None)
        review = {"first": first, "last": last,
                  "improved": bool(first and last and last["control"] - first["control"] >= 2)}
    end = plan.start_date + timedelta(weeks=WEEKS) - timedelta(days=1)
    return {
        "plan": {"start_date": plan.start_date.isoformat(), "end_date": end.isoformat(), "gym_days": gym_days},
        "today": today.isoformat(),
        "week": week, "weeks": WEEKS, "phase": phase_for(week),
        "day": (today - plan.start_date).days + 1,            # 1 on the first day; 0 or less before it
        "daily": [{"key": k, "label": label, "hint": hint, "done": k in done} for k, label, hint in DAILY],
        "smoked_today": smoked,
        "weekly": {
            "gym": {"done": len(_gym_days(user, plan, wk, wk + timedelta(days=6))), "target": len(gym_days) or 4,
                    "today": today in _gym_days(user, plan, today, today)},
            "practice": {"on": practice_on, "done": len(practice), "target": PRACTICE_TARGET, "today": "practice" in done},
        },
        "streak": _streak(user, today),
        "checkins": checkins,
        "checkin_due": {"week_start": this_checkin_week.isoformat(),
                        "done": any(c["week_start"] == this_checkin_week.isoformat() for c in checkins),
                        "baseline": this_checkin_week < plan.start_date},
        "review": review,
    }


def _allowed(user):
    from .access import can_use
    return can_use(user, "wellness")


def _today(user):
    from .day_views import local_now
    return local_now(user).date()


def _bad(msg):
    return Response({"error": msg}, status=status.HTTP_400_BAD_REQUEST)


def _parse_date(v):
    try:
        return date.fromisoformat(str(v))
    except ValueError:
        return None


class WellView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if not _allowed(request.user):
            return Response({"error": "Not turned on."}, status=status.HTTP_403_FORBIDDEN)
        return Response(card(request.user, _today(request.user)))

    def post(self, request):
        from .day_models import TimeGoal
        if not _allowed(request.user):
            return Response({"error": "Not turned on."}, status=status.HTTP_403_FORBIDDEN)
        start = _parse_date(request.data.get("start_date"))
        if not start:
            return _bad("start_date must be a date like 2026-12-14.")
        days = request.data.get("gym_days", [0, 2, 4, 5])
        if not isinstance(days, list) or not days or any(not isinstance(x, int) or not 0 <= x <= 6 for x in days):
            return _bad("gym_days must be weekdays 0 (Mon) to 6 (Sun).")
        end = start + timedelta(weeks=WEEKS) - timedelta(days=1)
        plan = WellPlan.objects.filter(user=request.user).first()
        goal = plan.gym_goal if plan and plan.gym_goal else None
        if goal is None:
            goal = TimeGoal(user=request.user, name="Gym")
        goal.minutes_per_day, goal.weekdays, goal.deadline, goal.starts, goal.is_active = 60, sorted(set(days)), end, start, True
        goal.save()
        WellPlan.objects.update_or_create(user=request.user, defaults={"start_date": start, "gym_goal": goal})
        return Response(card(request.user, _today(request.user)), status=status.HTTP_201_CREATED)

    def delete(self, request):
        plan = WellPlan.objects.filter(user=request.user).first()
        if plan:
            if plan.gym_goal:
                plan.gym_goal.is_active = False
                plan.gym_goal.save(update_fields=["is_active"])
            plan.delete()
        return Response({"plan": None})


class WellTickView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        from .day_models import SmokeLog
        if not _allowed(request.user) or not WellPlan.objects.filter(user=request.user).exists():
            return Response({"error": "Start the plan first."}, status=status.HTTP_403_FORBIDDEN)
        today = _today(request.user)
        d = _parse_date(request.data["date"]) if request.data.get("date") else today
        if not d or not today - timedelta(days=7) <= d <= today:
            return _bad("Tick today or the last week.")
        item, done = request.data.get("item"), request.data.get("done")
        if item not in DAILY_KEYS + list(WEEKLY) or not isinstance(done, bool):
            return _bad("Unknown item.")
        if item == "smoke_free":                              # the same answer as the smoke card
            if done:
                SmokeLog.objects.update_or_create(user=request.user, date=d, defaults={"smoked": False})
            else:
                SmokeLog.objects.filter(user=request.user, date=d, smoked=False).delete()
        else:
            row, _ = WellDay.objects.get_or_create(user=request.user, date=d)
            items = set(row.done)
            (items.add if done else items.discard)(item)
            row.done = sorted(items)
            row.save()
        return Response(card(request.user, today))


class WellCheckinView(APIView):
    permission_classes = [IsAuthenticated]

    def put(self, request):
        if not _allowed(request.user) or not WellPlan.objects.filter(user=request.user).exists():
            return Response({"error": "Start the plan first."}, status=status.HTTP_403_FORBIDDEN)
        today = _today(request.user)
        d = request.data
        week = _parse_date(d["week_start"]) if d.get("week_start") else card(request.user, today)["checkin_due"]["week_start"]
        week = _monday(week if isinstance(week, date) else date.fromisoformat(week))
        if week > _monday(today):
            return _bad("That week hasn't happened yet.")
        try:
            control, stress = int(d.get("control")), int(d.get("stress"))
            minutes = Decimal(str(d["minutes"])) if d.get("minutes") not in (None, "") else None
            drinks = int(d["drinks"]) if d.get("drinks") not in (None, "") else None
        except (TypeError, ValueError, InvalidOperation):
            return _bad("Control and stress are 0–10; minutes and drinks are numbers.")
        if not (0 <= control <= 10 and 0 <= stress <= 10) or (minutes is not None and not 0 <= minutes < 1000) \
                or (drinks is not None and not 0 <= drinks < 200):
            return _bad("Control and stress are 0–10; minutes and drinks are numbers.")
        WellCheckin.objects.update_or_create(user=request.user, week_start=week, defaults={
            "control": control, "stress": stress, "minutes": minutes, "drinks": drinks})
        return Response(card(request.user, today))
