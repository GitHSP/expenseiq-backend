from datetime import date
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from .day_models import DayPlan, Slot, SmokeLog, TimeGoal
from .day_views import goal_today
from .well import WellPlan, card


def at(d):
    return mock.patch("financial_planner.well._today", return_value=d)


class WellPlanTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="wp@example.test", username="wp", password="x-Test-12345",
                                                         is_staff=True)
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def start(self, today=date(2026, 12, 9)):
        with at(today):
            r = self.client.post("/api/fp/well/", {"start_date": "2026-12-14", "gym_days": [0, 2, 4, 5]}, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        return r.data

    def test_start_makes_a_gym_goal_that_starts_with_the_plan(self):
        out = self.start()
        self.assertEqual((out["week"], out["plan"]["end_date"]), (0, "2027-02-07"))
        self.assertTrue(out["checkin_due"]["baseline"])                       # this week: the starting point
        goal = TimeGoal.objects.get(user=self.user, name="Gym")
        self.assertFalse(goal_today(goal, date(2026, 12, 9)))               # not before the start
        self.assertTrue(goal_today(goal, date(2026, 12, 14)))               # a Monday in the plan
        self.assertFalse(goal_today(goal, date(2026, 12, 15)))              # a Tuesday: not a gym day
        self.assertFalse(goal_today(goal, date(2027, 2, 8)))                # after the 8 weeks

    def test_phases_ticks_smoke_card_and_streak(self):
        self.start()
        week3 = date(2026, 12, 29)                                           # a Tuesday in week 3
        with at(week3):
            for item in ("pelvic", "breathing", "water", "sleep", "smoke_free", "practice"):
                r = self.client.post("/api/fp/well/tick/", {"item": item, "done": True}, format="json")
                self.assertEqual(r.status_code, 200, r.data)
        out = r.data
        self.assertEqual((out["week"], out["phase"]["name"]), (3, "Train control"))
        self.assertTrue(all(i["done"] for i in out["daily"]))
        self.assertEqual(out["streak"], 1)
        self.assertEqual(out["weekly"]["practice"], {"on": True, "done": 1, "target": 3, "today": True})
        self.assertFalse(SmokeLog.objects.get(user=self.user, date=week3).smoked)   # same answer as the smoke card
        # A smoke logged on the smoke card un-ticks it here.
        SmokeLog.objects.filter(user=self.user, date=week3).update(smoked=True)
        out = card(self.user, week3)
        self.assertFalse(next(i for i in out["daily"] if i["key"] == "smoke_free")["done"])
        self.assertEqual(out["streak"], 0)

    def test_gym_counts_from_the_planner_slot_too(self):
        self.start()
        goal = TimeGoal.objects.get(user=self.user, name="Gym")
        plan = DayPlan.objects.create(user=self.user, date=date(2026, 12, 14), wake_time="07:00", bed_time="23:00")
        Slot.objects.create(plan=plan, start="18:00", end="19:00", title="Gym", kind="goal", goal=goal, done=True)
        with at(date(2026, 12, 16)):
            self.client.post("/api/fp/well/tick/", {"item": "gym", "done": True}, format="json")
        out = card(self.user, date(2026, 12, 16))
        self.assertEqual(out["weekly"]["gym"], {"done": 2, "target": 4, "today": True})

    def test_checkins_and_the_review(self):
        self.start()
        with at(date(2026, 12, 9)):
            r = self.client.put("/api/fp/well/checkin/", {"control": 3, "stress": 7, "minutes": 2.5}, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["checkins"][0]["week_start"], "2026-12-07")         # the starting point
        with at(date(2027, 2, 7)):                                                    # last Sunday of week 8
            r = self.client.put("/api/fp/well/checkin/", {"control": 7, "stress": 3, "drinks": 1}, format="json")
        self.assertTrue(r.data["review"]["improved"])
        with at(date(2027, 2, 7)):
            bad = self.client.put("/api/fp/well/checkin/", {"control": 11, "stress": 3}, format="json")
        self.assertEqual(bad.status_code, 400)

    def test_off_for_friends_unless_allowed_and_ending_stops_gym(self):
        friend = get_user_model().objects.create_user(email="fr@example.test", username="fr", password="x-Test-12345")
        c = APIClient()
        c.force_authenticate(friend)
        self.assertEqual(c.get("/api/fp/well/").status_code, 403)
        self.start()
        self.client.delete("/api/fp/well/")
        self.assertFalse(WellPlan.objects.exists())
        self.assertFalse(TimeGoal.objects.get(user=self.user, name="Gym").is_active)
