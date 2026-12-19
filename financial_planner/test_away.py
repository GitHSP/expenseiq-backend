from datetime import date
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from .citizen_models import Trip
from .models import RecurringItem
from .schedule import payments

TODAY = date(2026, 12, 16)


@mock.patch("financial_planner.fx._fetch")
class BookedTripTests(TestCase):
    """A booked vacation stops income for the days away, everywhere payments are used."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(email="aw@example.test", username="aw", password="x-Test-12345")
        RecurringItem.objects.create(user=self.user, label="Salary", amount=D("1400"), frequency="biweekly",
                                     anchor_date=date(2027, 3, 5), category="income")
        self.tips = RecurringItem.objects.create(user=self.user, label="Tips", amount=D("150"), frequency="weekly",
                                                 anchor_date=date(2027, 3, 1), category="income")
        RecurringItem.objects.create(user=self.user, label="Phone", amount=D("60"), due_day=20, category="fixed_expense")

    def income(self):
        return {(e["date"], e["label"].split(" (")[0]): e["amount"] for e in payments(self.user, date(2027, 4, 30), TODAY) if e["amount"] > 0}

    def test_booking_stops_income_for_the_days_away(self, _fetch):
        before = self.income()
        api = APIClient()
        api.force_authenticate(self.user)
        r = api.post("/api/fp/citizen/trips/", {"left": "2027-03-08", "returned": "2027-03-28", "destination": "India",
                                                 "reason": "vacation"}, format="json")
        self.assertEqual(r.status_code, 201)
        after = self.income()
        # Tips: Mar 15 and 22 fall wholly in the trip: gone. Mar 8 pays for Mar 2-8 (1 day away).
        self.assertNotIn((date(2027, 3, 15), "Tips"), after)
        self.assertNotIn((date(2027, 3, 22), "Tips"), after)
        self.assertEqual(after[(date(2027, 3, 8), "Tips")], D("150") - (D("150") / 7).quantize(D("0.01")))
        # Salary Mar 19 pays for Mar 6-19, 12 days away: 1400 * 12/14 cut.
        self.assertEqual(after[(date(2027, 3, 19), "Salary")], D("1400") - D("1200.00"))
        self.assertEqual(after[(date(2027, 4, 16), "Salary")], before[(date(2027, 4, 16), "Salary")])   # after: untouched
        self.tips.refresh_from_db()
        self.assertEqual(self.tips.amount, D("150"))                              # the Planner isn't changed

    def test_paid_time_off_only_stops_tips(self, _fetch):
        from .vacation import remember_pay
        remember_pay(self.user, False)
        Trip.objects.create(user=self.user, left=date(2027, 3, 8), returned=date(2027, 3, 28), destination="India")
        after = self.income()
        self.assertEqual(after[(date(2027, 3, 19), "Salary")], D("1400"))
        self.assertNotIn((date(2027, 3, 15), "Tips"), after)

    def test_work_trips_and_open_trips_do_not_count(self, _fetch):
        before = self.income()
        Trip.objects.create(user=self.user, left=date(2027, 3, 8), returned=date(2027, 3, 28), destination="US", reason="work")
        Trip.objects.create(user=self.user, left=date(2027, 4, 1), destination="India")       # no return date
        self.assertEqual(self.income(), before)

    def test_the_trip_plan_does_its_own_sums_and_shows_booked(self, _fetch):
        from .vacation import plan
        before = plan(self.user, "vancouver", date(2027, 3, 8), date(2027, 3, 28), today=TODAY, unpaid=True)
        t = Trip.objects.create(user=self.user, left=date(2027, 3, 8), returned=date(2027, 3, 28), destination="Vancouver")
        p = plan(self.user, "vancouver", date(2027, 3, 8), date(2027, 3, 28), today=TODAY, unpaid=True)
        self.assertEqual((before["booked"], p["booked"]), (None, t.id))
        for k in ("home", "back", "pay", "ready_total"):
            self.assertEqual(p[k], before[k], k)                          # cut once, not twice
        self.assertEqual(len(p["home"]["no_income"]), 3)                  # tips Mar 8, 15, 22
