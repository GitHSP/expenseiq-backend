from datetime import date, datetime
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from expenses.models import Account, Statement

from .models import ChecklistItem, Debt, RecurringItem
from .services import get_or_create_month_plan


class NotOnStatementTests(TestCase):
    """Ticked Planner payments count until a chequing statement covers the day they were paid."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(email="nos@example.test", username="nos", password="x-Test-12345")
        RecurringItem.objects.create(user=self.user, label="Pay", amount=3000, category="income", due_day=1)
        RecurringItem.objects.create(user=self.user, label="Rent", amount=900, category="fixed_expense", due_day=1)
        RecurringItem.objects.create(user=self.user, label="Phone", amount=60, category="fixed_expense", due_day=5,
                                     paid_by_card=True)
        self.card = Debt.objects.create(user=self.user, name="Card A", debt_type="credit_card", current_balance=D("1000"),
                                        credit_limit=D("2000"), annual_interest_rate=D("0"), minimum_payment=D("100"), due_day=20)
        self.api = APIClient()
        self.api.force_authenticate(self.user)
        p = mock.patch("financial_planner.day_views.local_now", return_value=datetime(2026, 12, 14, 9, 0))
        p.start()
        self.addCleanup(p.stop)
        with mock.patch("django.utils.timezone.localdate", return_value=date(2026, 12, 14)):
            self.plan, _ = get_or_create_month_plan(self.user, 2026, 12)
        self.bank = Account.objects.create(user=self.user, name="Chequing", kind="chequing")

    def tick(self, label_part, day, paid=None):
        item = ChecklistItem.objects.get(monthly_plan=self.plan, label__icontains=label_part)
        item.is_completed = True
        item.paid_amount = paid
        item.completed_at = timezone.make_aware(datetime(2026, 12, day, 12, 0))
        item.save()
        return item

    def statement_to(self, day):
        Statement.objects.create(user=self.user, account=self.bank, filename="s.pdf",
                                 period_start=date(2026, 11, 1), period_end=day)

    def get(self):
        return self.api.get("/api/fp/not-on-statement/").data

    def test_ticked_payments_count_until_the_statement_covers_them(self):
        self.statement_to(date(2026, 11, 30))
        self.tick("Rent", 1)
        card = self.tick("Card A", 10, paid=D("250"))
        self.tick("Phone", 5)                              # paid by card: the bank doesn't move
        data = self.get()
        self.assertEqual(data["through"], "2026-11-30")
        self.assertEqual(data["total"], "1150.00")
        self.assertEqual([i["amount"] for i in data["items"]], ["900.00", "250.00"])
        # A statement through the 5th has the rent; the card payment on the 10th is still to come.
        self.statement_to(date(2026, 12, 5))
        data = self.get()
        self.assertEqual((data["total"], [i["label"] for i in data["items"]]), ("250.00", [card.label]))
        # The month's statement: nothing left to add.
        self.statement_to(date(2026, 12, 31))
        self.assertEqual(self.get()["total"], "0.00")

    def test_no_statement_yet_counts_everything_ticked(self):
        self.tick("Rent", 2)
        data = self.get()
        self.assertIsNone(data["through"])
        self.assertEqual(data["total"], "900.00")

    def test_unticked_and_income_dont_count(self):
        self.statement_to(date(2026, 11, 30))
        self.assertEqual(self.get()["total"], "0.00")
