from datetime import date, timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from . import citizenship
from .citizen_models import Activity, Address, CitizenProfile, Stay, Trip

TODAY = date(2026, 12, 2)


class CountTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="c1", email="c1@example.test", password="x-Pass-12345")

    def profile(self, pr):
        return CitizenProfile.objects.create(user=self.user, pr_date=pr)

    def test_pr_days_count_in_full(self):
        p = self.profile(date(2024, 1, 1))
        c = citizenship.count(p, [], [], TODAY)
        self.assertEqual(c["full_days"], (TODAY - date(2024, 1, 1)).days)
        self.assertEqual(c["half_credit"], 0)

    def test_leave_and_return_days_count_as_in_canada(self):
        p = self.profile(date(2024, 1, 1))
        t = Trip.objects.create(user=self.user, left=date(2025, 3, 1), returned=date(2025, 3, 11), destination="India")
        before = citizenship.count(p, [], [], TODAY)["full_days"]
        after = citizenship.count(p, [t], [], TODAY)["full_days"]
        self.assertEqual(before - after, 9)                      # Mar 2..10
        self.assertEqual(citizenship.trip_days(t), 9)

    def test_days_before_pr_are_half_and_capped(self):
        p = self.profile(date(2024, 1, 1))
        s = Stay.objects.create(user=self.user, start=date(2021, 1, 1), status="work")   # until PR
        c = citizenship.count(p, [], [s], TODAY)
        self.assertEqual(c["half_days"], (date(2024, 1, 1) - date(2021, 12, 2)).days)
        self.assertEqual(c["half_credit"], min(c["half_days"] // 2, 365))
        self.assertLessEqual(c["half_credit"], 365)

    def test_no_stay_means_nothing_before_pr(self):
        p = self.profile(date(2024, 1, 1))
        self.assertEqual(citizenship.count(p, [], [], TODAY)["half_days"], 0)

    def test_earliest_date(self):
        p = self.profile(date(2024, 1, 1))
        # 1,095 days from Jan 1 2024 (a leap year) is Dec 30 2026, so Dec 31 is the first day to apply.
        self.assertEqual(citizenship.earliest(p, [], [], TODAY), date(2026, 12, 31))
        t = Trip.objects.create(user=self.user, left=date(2025, 3, 1), returned=date(2025, 3, 11), destination="India")
        self.assertEqual(citizenship.earliest(p, [t], [], TODAY), date(2027, 1, 9))

    def test_future_trip_pushes_the_date(self):
        p = self.profile(date(2024, 1, 1))
        t = Trip.objects.create(user=self.user, left=date(2026, 12, 10), returned=date(2026, 12, 31), destination="India")
        self.assertEqual(citizenship.earliest(p, [t], [], TODAY), date(2026, 12, 31) + timedelta(days=20))

    def test_open_trip_never_reaches(self):
        p = self.profile(date(2024, 1, 1))
        t = Trip.objects.create(user=self.user, left=date(2026, 11, 1), destination="India")
        self.assertIsNone(citizenship.earliest(p, [t], [], TODAY))

    def test_gaps(self):
        start = date(2021, 12, 2)
        Address.objects.create(user=self.user, start=date(2020, 1, 1), end=date(2023, 5, 31), street="1 A St", city="X")
        Address.objects.create(user=self.user, start=date(2023, 7, 1), street="2 B St", city="X")
        g = citizenship.gaps(Address.objects.filter(user=self.user), start, TODAY)
        self.assertEqual(g, [{"from": "2023-06-01", "to": "2023-06-30", "days": 30}])
        self.assertEqual(citizenship.gaps(Activity.objects.none(), start, TODAY)[0]["from"], "2021-12-02")


class ApiTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="c2", email="c2@example.test", password="x-Pass-12345")
        self.other = get_user_model().objects.create_user(username="c3", email="c3@example.test", password="x-Pass-12345")
        self.api = APIClient()
        self.api.force_authenticate(self.user)

    def test_flow(self):
        r = self.api.put("/api/fp/citizen/", {"pr_date": "2024-01-01"}, format="json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["pr_date"], "2024-01-01")
        r = self.api.post("/api/fp/citizen/trips/", {"left": "2025-03-01", "returned": "2025-03-11", "destination": "India"}, format="json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.data["trips"][0]["days_away"], 9)
        tid = r.data["trips"][0]["id"]
        r = self.api.patch(f"/api/fp/citizen/trips/{tid}/", {"returned": "2025-03-21"}, format="json")
        self.assertEqual(r.data["trips"][0]["days_away"], 19)
        r = self.api.patch(f"/api/fp/citizen/trips/{tid}/", {"returned": "2025-02-01"}, format="json")
        self.assertEqual(r.status_code, 400)
        r = self.api.post("/api/fp/citizen/addresses/", {"start": "2024-01-01", "street": "1 A St", "city": "Toronto"}, format="json")
        self.assertEqual(r.status_code, 201)
        r = self.api.post("/api/fp/citizen/nope/", {}, format="json")
        self.assertEqual(r.status_code, 404)

    def test_only_own_rows(self):
        t = Trip.objects.create(user=self.other, left=date(2025, 1, 1), destination="US")
        self.assertEqual(self.api.get("/api/fp/citizen/").data["trips"], [])
        self.api.delete(f"/api/fp/citizen/trips/{t.id}/")
        self.assertTrue(Trip.objects.filter(pk=t.id).exists())


class MoreTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="c4", email="c4@example.test", password="x-Pass-12345")
        self.api = APIClient()
        self.api.force_authenticate(self.user)

    def test_student_days_count_half(self):
        # Studied from Sep 2020, PR on Jun 15 2023: the student days inside the window count as half.
        p = CitizenProfile.objects.create(user=self.user, pr_date=date(2023, 6, 15))
        s = Stay.objects.create(user=self.user, start=date(2020, 9, 1), status="study")
        c = citizenship.count(p, [], [s], TODAY)
        self.assertEqual(c["half_days"], (date(2023, 6, 15) - date(2021, 12, 2)).days)
        self.assertEqual(c["half_credit"], c["half_days"] // 2)    # 560 days in the window -> 280
        self.assertEqual(c["total"], c["full_days"] + c["half_credit"])
        p.pr_date = date(2025, 1, 1)                               # a later PR: the student days bring the date forward
        self.assertLess(citizenship.earliest(p, [], [s], TODAY), citizenship.earliest(p, [], [], TODAY))

    def test_taxes_language_passport_checklist(self):
        r = self.api.put("/api/fp/citizen/", {"pr_date": "2023-06-15", "tax_years_filed": [2022, 2023, 2024, 2015],
                                               "language_proof": "College diploma"}, format="json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["taxes"]["filed"], [2022, 2023, 2024])     # 2015 is outside the 5 years
        done = {c["id"]: c["done"] for c in r.data["checklist"]}
        self.assertTrue(done["taxes"] and done["language"])
        self.assertFalse(done["addresses"])
        self.assertEqual(self.api.put("/api/fp/citizen/", {"tax_years_filed": "2022"}, format="json").status_code, 400)

        r = self.api.post("/api/fp/citizen/passports/", {"kind": "passport", "country": "India", "number": "Z1234567",
                                                          "issued": "2019-01-01", "expires": "2029-01-01"}, format="json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.data["passports"][0]["number"], "Z1234567")
        from .citizen_models import TravelDoc
        self.assertNotIn("Z1234567", TravelDoc.objects.get().number_sealed)      # encrypted at rest

    def test_police_certificate_for_long_stay(self):
        CitizenProfile.objects.create(user=self.user, pr_date=date(2021, 1, 1))
        Trip.objects.create(user=self.user, left=date(2024, 1, 1), returned=date(2024, 8, 1), destination="India")
        Trip.objects.create(user=self.user, left=date(2025, 1, 1), returned=date(2025, 2, 1), destination="US")
        r = self.api.get("/api/fp/citizen/")
        self.assertEqual([p["country"] for p in r.data["police"]], ["India"])
        police = next(c for c in r.data["checklist"] if c["id"] == "police")
        self.assertFalse(police["done"])
        self.assertEqual(police["note"], "India")
