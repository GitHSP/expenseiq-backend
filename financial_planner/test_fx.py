from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from .fx import reconvert
from .models import ChecklistItem, Debt, MonthlyPlan, RecurringItem


class RateRefreshTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="fx@example.test", username="fx", password="x-Test-12345")
        self.rec = RecurringItem.objects.create(user=self.user, label="Home RD", amount=Decimal("80.00"), due_day=11,
                                                original_amount=Decimal("5000"), original_currency="INR")
        self.cad = RecurringItem.objects.create(user=self.user, label="Phone", amount=Decimal("40"), due_day=5)
        self.loan = Debt.objects.create(user=self.user, name="Study loan", debt_type="loan", current_balance=Decimal("1600"),
                                        annual_interest_rate=Decimal("9"), minimum_payment=Decimal("160"), due_day=25,
                                        original_currency="INR", original_current_balance=Decimal("100000"),
                                        original_minimum_payment=Decimal("10000"))
        old = MonthlyPlan.objects.create(user=self.user, year=2026, month=11)
        now = MonthlyPlan.objects.create(user=self.user, year=2026, month=12)
        self.past = ChecklistItem.objects.create(monthly_plan=old, label="RD", amount=Decimal("80"), category="fixed_expense",
                                                 original_amount=Decimal("5000"), original_currency="INR")
        self.ticked = ChecklistItem.objects.create(monthly_plan=now, label="RD paid", amount=Decimal("80"), category="fixed_expense",
                                                   is_completed=True, original_amount=Decimal("5000"), original_currency="INR")
        self.open = ChecklistItem.objects.create(monthly_plan=now, label="RD due", amount=Decimal("80"), category="fixed_expense",
                                                 original_amount=Decimal("5000"), original_currency="INR")

    def test_rupee_amounts_follow_todays_rate(self):
        reconvert(self.user, {"INR": Decimal("62.5")}, today=date(2026, 12, 10))
        for o in (self.rec, self.cad, self.loan, self.past, self.ticked, self.open):
            o.refresh_from_db()
        self.assertEqual(self.rec.amount, Decimal("80.00"))
        self.assertEqual((self.loan.current_balance, self.loan.minimum_payment), (Decimal("1600.00"), Decimal("160.00")))
        reconvert(self.user, {"INR": Decimal("64")}, today=date(2026, 12, 10))
        for o in (self.rec, self.cad, self.loan, self.past, self.ticked, self.open):
            o.refresh_from_db()
        self.assertEqual(self.rec.amount, Decimal("78.13"))
        self.assertEqual(self.rec.original_amount, Decimal("5000.00"))           # what was typed stays
        self.assertEqual(self.cad.amount, Decimal("40.00"))                       # CAD items untouched
        self.assertEqual((self.loan.current_balance, self.loan.minimum_payment), (Decimal("1562.50"), Decimal("156.25")))
        self.assertEqual(self.loan.original_current_balance, Decimal("100000.00"))
        self.assertEqual(self.open.amount, Decimal("78.13"))                      # unpaid this month: moves
        self.assertEqual((self.ticked.amount, self.past.amount), (Decimal("80.00"), Decimal("80.00")))   # history stays

    def test_api_private_and_checks_the_rates(self):
        c = APIClient()
        self.assertEqual(c.post("/api/fp/refresh-rates/", {"rates": {"INR": 64}}, format="json").status_code, 401)
        c.force_authenticate(self.user)
        self.assertEqual(c.post("/api/fp/refresh-rates/", {"rates": {"INR": "abc", "XYZ": 3}}, format="json").status_code, 400)
        r = c.post("/api/fp/refresh-rates/", {"rates": {"INR": 64}}, format="json")
        self.assertEqual(r.status_code, 200)
        self.assertGreater(r.json()["changed"], 0)


class CurrentRatesTests(TestCase):
    """One source of rates for every page: what the app sent, else the server's, else the user's own amounts."""

    def test_saved_app_rates_then_user_amounts(self):
        from unittest import mock
        from django.contrib.auth import get_user_model
        from .fx import current_rates, save_rates
        from .models import RecurringItem
        user = get_user_model().objects.create_user(email="cr@example.test", username="cr", password="x-Test-12345")
        RecurringItem.objects.create(user=user, label="Home bill", amount=Decimal("80"), due_day=5,
                                     original_amount=Decimal("5000"), original_currency="INR")
        with mock.patch("financial_planner.fx._fetch"):
            self.assertEqual(current_rates(user)["INR"], 62.5)          # from the user's own rupee amount
            save_rates({"INR": 64.2, "USD": 0.71}, user)
            r = current_rates(user)
        self.assertEqual((r["INR"], r["USD"], r["CAD"]), (64.2, 0.71, 1.0))
