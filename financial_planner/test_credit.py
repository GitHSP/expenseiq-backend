from datetime import date

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from .credit import band, outlook
from .models import Debt
from .usage_plan import UsageTarget


class CreditOutlookTests(TestCase):
    def test_bands(self):
        self.assertEqual([band(u) for u in (95, 90, 89.9, 50, 29, 5)], [0, 0, 1, 2, 4, 5])

    def test_outlook_only_when_usage_drops_a_band(self):
        rows = outlook(600, 93, [("2026-12", 90), ("2027-01", 85), ("2027-02", 69), ("2027-03", 65), ("2027-04", 49)])
        self.assertEqual([(r["month"], r["shows_in"], r["under"]) for r in rows],
                         [("2027-01", "2027-02", 90), ("2027-02", "2027-03", 70), ("2027-04", "2027-05", 50)])
        self.assertEqual((rows[0]["score_low"], rows[0]["score_high"]), (610, 625))
        self.assertEqual(outlook(890, 95, [("2027-01", 5)])[0]["score_high"], 900)      # never over 900


class CreditApiTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="cr@example.com", email="cr@example.com", password="pw-12345678")
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        Debt.objects.create(user=self.user, name="Visa", debt_type="credit_card", current_balance=930,
                            credit_limit=1000, annual_interest_rate="19.99", minimum_payment=30, due_day=20)

    def test_scores_history_and_outlook(self):
        self.assertEqual(self.client.post("/api/fp/credit/", {"bureau": "equifax", "score": 950, "as_of": "2026-12-01"},
                                          format="json").status_code, 400)
        self.client.post("/api/fp/credit/", {"bureau": "transunion", "score": 653, "as_of": "2026-11-26"}, format="json")
        res = self.client.post("/api/fp/credit/", {"bureau": "transunion", "score": 656, "as_of": "2026-12-03"}, format="json")
        tu = res.data["bureaus"][0]
        self.assertEqual((tu["score"], tu["change"], len(tu["history"])), (656, 3, 2))
        self.assertEqual(res.data["cards_over_90"], ["Visa"])
        self.assertFalse(res.data["has_plan"])
        today = date.today()
        UsageTarget.objects.create(user=self.user, month=date(today.year, today.month, 1), target=60)
        tu = self.client.get("/api/fp/credit/").data["bureaus"][0]
        self.assertEqual(tu["outlook"][0]["under"], 70)          # 93% -> 60%: two bands down this month
        # Same day replaces it; delete is per user.
        self.client.post("/api/fp/credit/", {"bureau": "transunion", "score": 660, "as_of": "2026-12-03"}, format="json")
        tu = self.client.get("/api/fp/credit/").data["bureaus"][0]
        self.assertEqual((tu["score"], len(tu["history"])), (660, 2))
        self.client.delete(f"/api/fp/credit/{tu['id']}/")
        self.assertEqual(self.client.get("/api/fp/credit/").data["bureaus"][0]["score"], 653)

    def test_aurora(self):
        from assistant.tools import add_credit_score, get_credit_score
        self.assertTrue(add_credit_score(self.user, "equifax", 594, "2026-12-01")["ok"])
        self.assertFalse(add_credit_score(self.user, "experian", 600)["ok"])
        self.assertEqual(get_credit_score(self.user)["bureaus"][0]["score"], 594)
