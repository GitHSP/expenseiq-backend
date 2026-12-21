from datetime import date
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase

from financial_planner.models import ChecklistItem, Debt, MonthlyPlan

TODAY = date(2026, 12, 21)


@mock.patch("assistant.tools.date")
class TickEarlierMonthTests(TestCase):
    """Aurora can tick an earlier month's checklist item; balances stay as they are."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(email="tk@example.test", username="tk", password="x-Test-12345")
        self.card = Debt.objects.create(user=self.user, name="Card A", debt_type="credit_card", current_balance=D("900"),
                                        credit_limit=D("1000"), annual_interest_rate=D("0"), minimum_payment=D("50"))
        oct_plan = MonthlyPlan.objects.create(user=self.user, year=2026, month=10)
        self.ins = ChecklistItem.objects.create(monthly_plan=oct_plan, label="Insurance", amount=D("85"),
                                                category="auto_debit", due_day=10)
        self.pay = ChecklistItem.objects.create(monthly_plan=oct_plan, label="Card A minimum", amount=D("50"),
                                                category="debt_min", linked_debt=self.card)

    def call(self, d, **kw):
        from assistant.tools import toggle_checklist_item
        d.today.return_value = TODAY
        d.side_effect = lambda *a, **k: date(*a, **k)
        return toggle_checklist_item(self.user, **kw)

    def test_ticks_october(self, d):
        r = self.call(d, label="Insurance", month="2026-10")
        self.assertTrue(r["ok"], r)
        self.ins.refresh_from_db()
        self.assertTrue(self.ins.is_completed)

    def test_earlier_month_leaves_the_card_balance(self, d):
        self.assertTrue(self.call(d, label="Card A", month="2026-10")["ok"])
        self.card.refresh_from_db()
        self.assertEqual(self.card.current_balance, D("900"))

    def test_future_and_bad_months_are_refused(self, d):
        self.assertFalse(self.call(d, label="Insurance", month="2027-01")["ok"])
        self.assertFalse(self.call(d, label="Insurance", month="October")["ok"])
        self.assertFalse(self.call(d, label="Insurance", month="2026-09")["ok"])     # no checklist then
