from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from .models import ChecklistItem, EmergencyFund, MonthlyPlan


class PaidAmountTests(TestCase):
    """Any payment can be ticked at the amount really paid, not only cards and loans."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(username="pa@example.com", email="pa@example.com", password="pw-12345678")
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        today = date.today()
        self.plan = MonthlyPlan.objects.create(user=self.user, year=today.year, month=today.month)

    def tick(self, item, **body):
        r = self.client.post(f"/api/fp/checklist/{item.id}/toggle/", body, format="json")
        self.assertEqual(r.status_code, 200)
        item.refresh_from_db()
        return r.data

    def test_a_bill_at_another_amount_then_undone(self):
        bill = ChecklistItem.objects.create(monthly_plan=self.plan, label="Phone bill", amount=Decimal("22.88"), category="fixed_expense")
        self.tick(bill, amount="31.50")
        self.assertEqual((bill.is_completed, bill.amount, bill.paid_amount), (True, Decimal("22.88"), Decimal("31.50")))
        self.tick(bill)
        self.assertEqual((bill.is_completed, bill.paid_amount), (False, None))
        self.tick(bill)                                                # the planned amount
        self.assertIsNone(bill.paid_amount)

    def test_savings_add_what_was_put_in(self):
        fund = EmergencyFund.objects.create(user=self.user, target_amount=1000, current_balance=100)
        item = ChecklistItem.objects.create(monthly_plan=self.plan, label="Emergency fund", amount=Decimal("50"), category="savings")
        self.tick(item, amount="80")
        fund.refresh_from_db()
        self.assertEqual(fund.current_balance, Decimal("180.00"))
