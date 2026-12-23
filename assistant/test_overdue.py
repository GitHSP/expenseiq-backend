from datetime import datetime, timezone as tz
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase

from financial_planner.models import ChecklistItem, MonthlyPlan

from .tools import get_upcoming_payments


class OverdueTests(TestCase):
    """Overdue means past the due date, not past the "better to pay 3 days before" tip."""

    def test_overdue_goes_by_the_due_date(self):
        user = get_user_model().objects.create_user(email="od@example.test", username="od", password="x-Test-12345")
        plan = MonthlyPlan.objects.create(user=user, year=2026, month=12)
        for label, day in (("Study Loan", 25), ("Due today", 23), ("Late Card", 22)):
            ChecklistItem.objects.create(monthly_plan=plan, label=label, amount=Decimal("100"), due_day=day, category="debt_min")
        with mock.patch("financial_planner.day_views.timezone.now", return_value=datetime(2026, 12, 23, 17, 0, tzinfo=tz.utc)):
            rows = {r["label"]: r for r in get_upcoming_payments(user)["upcoming_payments"]}
        self.assertEqual({k: r["overdue"] for k, r in rows.items()},
                         {"Study Loan": False, "Due today": False, "Late Card": True})
        self.assertEqual((rows["Study Loan"]["due_date"], rows["Study Loan"]["better_to_pay_by"]), ("2026-12-25", "2026-12-22"))
