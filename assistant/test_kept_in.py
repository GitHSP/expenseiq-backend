from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase

from financial_planner.models import Debt

from .tools import get_financial_summary


class KeptInCurrencyTests(TestCase):
    """A debt kept in rupees shows its own rupee figures, not today's conversion."""

    def test_summary_gives_the_debts_own_rupee_amounts(self):
        user = get_user_model().objects.create_user(email="inr@example.test", username="inr", password="x-Test-12345")
        Debt.objects.create(user=user, name="Study Loan", debt_type="loan", current_balance=Decimal("1000"),
                            annual_interest_rate=Decimal("9"), minimum_payment=Decimal("50"), due_day=5,
                            original_currency="INR", original_current_balance=Decimal("60000"),
                            original_minimum_payment=Decimal("3000"))
        Debt.objects.create(user=user, name="Card", current_balance=Decimal("200"), annual_interest_rate=Decimal("20"),
                            minimum_payment=Decimal("10"), due_day=12)
        rows = {d["name"]: d for d in get_financial_summary(user)["active_debts"]}
        self.assertEqual(rows["Study Loan"]["kept_in"], "INR")
        self.assertEqual(rows["Study Loan"]["balance_in_INR"], "60000.00")
        self.assertEqual(rows["Study Loan"]["minimum_in_INR"], "3000.00")
        self.assertNotIn("kept_in", rows["Card"])
