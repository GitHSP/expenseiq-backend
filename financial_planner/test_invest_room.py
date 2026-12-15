from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from .models import Debt, EmergencyFund, RecurringItem


class InvestRoomTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="ir@example.com", email="ir@example.com", password="pw-12345678")
        self.api = APIClient()
        self.api.force_authenticate(self.user)
        RecurringItem.objects.create(user=self.user, label="Pay", amount=3000, category="income", due_day=15)
        RecurringItem.objects.create(user=self.user, label="Rent", amount=1200, category="fixed_expense", due_day=1)
        self.card = Debt.objects.create(user=self.user, name="Visa", debt_type="credit_card", current_balance=500,
                                        credit_limit=5000, annual_interest_rate="19.99", minimum_payment=40, due_day=20)
        EmergencyFund.objects.create(user=self.user, current_balance=300, target_amount=1000, monthly_contribution=100)

    def test_left_after_the_planners_plan_and_what_to_weigh_first(self):
        r = self.api.get("/api/fp/invest-room/").data
        plan = r["by_plan"]
        left = (Decimal(r["income"]) - Decimal(plan["bills"]) - Decimal(plan["savings"])
                - Decimal(plan["debt_payments"]) - Decimal(plan["debt_extra"]))
        self.assertEqual(Decimal(plan["left"]), left)
        self.assertEqual(Decimal(r["safe_monthly"]), max(left, Decimal("0")))
        self.assertIsNone(r["by_statements"])                     # no statements: the Planner only
        self.assertEqual(r["emergency_fund"]["percent"], 30.0)
        self.assertEqual(r["weigh_first"], ["fund", "debts"])       # fund not full; a 19.99% card
        self.assertEqual(r["debts"][0]["name"], "Visa")
        self.assertTrue(r["debts"][0]["high"])
        self.assertIn("not investment advice", r["note"])

    def test_nothing_to_weigh_when_the_fund_is_full_and_no_dear_debt(self):
        self.card.annual_interest_rate = Decimal("3.5")
        self.card.save()
        EmergencyFund.objects.filter(user=self.user).update(current_balance=1000)
        r = self.api.get("/api/fp/invest-room/").data
        self.assertEqual(r["weigh_first"], [])
        self.assertEqual(r["high_rate_debt"], "0.00")

    def test_a_third_biweekly_paycheque_is_not_counted(self):
        from datetime import date
        from .invest_room import build_invest_room
        RecurringItem.objects.filter(user=self.user, label="Pay").update(
            amount=1500, frequency="biweekly", due_day=None, anchor_date=date(2027, 1, 1))
        # January 2027 has paydays on the 1st, 15th and 29th: only two are counted.
        r = build_invest_room(self.user, today=date(2026, 12, 15))
        self.assertEqual(Decimal(r["income"]), Decimal("3000.00"))
        self.assertEqual(Decimal(r["bonus_paycheque"]), Decimal("1500.00"))
