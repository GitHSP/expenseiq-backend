from datetime import date, datetime
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from expenses.models import Account

from .models import Debt, RecurringItem
from .services import get_or_create_month_plan

TODAY = date(2026, 12, 14)


@mock.patch("django.utils.timezone.localdate", return_value=TODAY)
class TodayMoneyTests(TestCase):
    """The Dashboard's Today block: safe to spend, next payday, below zero, full cards."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(email="tm@example.test", username="tm", password="x-Test-12345")
        RecurringItem.objects.create(user=self.user, label="Pay", amount=2000, category="income", due_day=19)
        RecurringItem.objects.create(user=self.user, label="Phone", amount=60, category="fixed_expense", due_day=15)
        Debt.objects.create(user=self.user, name="Card A", debt_type="credit_card", current_balance=D("950"),
                            credit_limit=D("1000"), annual_interest_rate=D("0"), minimum_payment=D("50"), due_day=17)
        Debt.objects.create(user=self.user, name="Card B", debt_type="credit_card", current_balance=D("200"),
                            credit_limit=D("1000"), annual_interest_rate=D("0"), minimum_payment=D("20"), due_day=18)
        self.bank = Account.objects.create(user=self.user, name="Chequing", kind="chequing", current_balance=D("500"),
                                           balance_updated_at=timezone.make_aware(datetime(2026, 12, 14, 8, 0)))
        self.api = APIClient()
        self.api.force_authenticate(self.user)
        p = mock.patch("financial_planner.day_views.local_now", return_value=datetime(2026, 12, 14, 9, 0))
        p.start()
        self.addCleanup(p.stop)
        with mock.patch("django.utils.timezone.localdate", return_value=TODAY):
            get_or_create_month_plan(self.user, 2026, 12)

    def get(self):
        res = self.api.get("/api/fp/today-money/")
        self.assertEqual(res.status_code, 200)
        return res.data

    def test_payday_cards_and_no_warning(self, _):
        data = self.get()
        self.assertEqual(data["bank_now"], "500.00")
        self.assertEqual(data["next_payday"], "2026-12-19")
        self.assertIsNone(data["below_zero"])
        self.assertIsNotNone(data["safe_to_spend"])
        self.assertLessEqual(D(data["safe_to_spend"]), D("500"))
        self.assertEqual([(c["name"], c["usage"], c["nearly_full"]) for c in data["cards"]],
                         [("Card A", 95, True), ("Card B", 20, False)])

    def test_below_zero_before_payday(self, _):
        self.bank.current_balance = D("40")
        self.bank.save()
        data = self.get()
        self.assertEqual(data["below_zero"]["date"], "2026-12-15")
        self.assertEqual(D(data["below_zero"]["balance"]), D("-20"))
        self.assertEqual(data["safe_to_spend"], "0.00")

    def test_needs_sign_in(self, _):
        self.assertIn(APIClient().get("/api/fp/today-money/").status_code, (401, 403))
