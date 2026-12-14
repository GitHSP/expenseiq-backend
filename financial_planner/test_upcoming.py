from datetime import date, datetime
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from expenses.models import Account

from .models import ChecklistItem, Debt, RecurringItem
from .services import get_or_create_month_plan

TODAY = date(2026, 12, 14)


@mock.patch("django.utils.timezone.localdate", return_value=TODAY)
class UpcomingTests(TestCase):
    """Upcoming: the shared schedule to the end of the month, with the bank balance after each payment."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(email="up@example.test", username="up", password="x-Test-12345")
        RecurringItem.objects.create(user=self.user, label="Pay", amount=2000, category="income", due_day=19)
        RecurringItem.objects.create(user=self.user, label="Phone", amount=60, category="fixed_expense", due_day=15)
        RecurringItem.objects.create(user=self.user, label="Gym", amount=40, category="fixed_expense", due_day=16,
                                     paid_by_card=True)
        RecurringItem.objects.create(user=self.user, label="Rent", amount=900, category="fixed_expense", due_day=28)
        self.card = Debt.objects.create(user=self.user, name="Card A", debt_type="credit_card", current_balance=D("900"),
                                        credit_limit=D("1000"), annual_interest_rate=D("0"), minimum_payment=D("50"), due_day=17)
        Account.objects.create(user=self.user, name="Chequing", kind="chequing", current_balance=D("500"),
                               balance_updated_at=timezone.make_aware(datetime(2026, 12, 14, 8, 0)))
        self.api = APIClient()
        self.api.force_authenticate(self.user)
        p = mock.patch("financial_planner.day_views.local_now", return_value=datetime(2026, 12, 14, 9, 0))
        p.start()
        self.addCleanup(p.stop)
        with mock.patch("django.utils.timezone.localdate", return_value=TODAY):
            self.plan, _ = get_or_create_month_plan(self.user, 2026, 12)

    def get(self):
        res = self.api.get("/api/fp/upcoming/")
        self.assertEqual(res.status_code, 200)
        return res.data

    def row(self, data, label):
        return next(r for r in data["rows"] if r["label"].startswith(label) or label in r["label"])

    def test_balance_after_each_payment_and_the_payday(self, _):
        data = self.get()
        self.assertEqual(data["bank_now"], "500.00")
        self.assertEqual((data["balance_source"], data["bank_account"]["typed"]), ("typed", "500.00"))
        self.assertEqual([b["name"] for b in data["bank_accounts"]], ["Chequing"])
        self.assertEqual(data["payday"], "2026-12-19")
        dates = [r["date"] for r in data["rows"]]
        self.assertEqual(dates, sorted(dates))
        self.assertEqual(self.row(data, "Phone")["balance_after"], "440.00")
        gym = self.row(data, "Gym")
        self.assertTrue(gym["by_card"])
        self.assertIsNone(gym["balance_after"])                 # on a card: the bank doesn't move
        card = next(r for r in data["rows"] if r["card"])
        paid = -D(card["amount"])
        self.assertEqual(D(card["balance_after"]), D("440") - paid)
        self.assertEqual(card["card"]["usage_before"], 90.0)
        self.assertEqual(card["card"]["usage_after"], float((D("900") - paid) / 10))
        pay = self.row(data, "Pay")
        self.assertTrue(pay["payday"])
        self.assertEqual(D(pay["balance_after"]), D("440") - paid + D("2000"))
        self.assertEqual(D(data["lowest_before_payday"]), D("440") - paid)
        # This month's rows can be ticked here: they carry their checklist item.
        self.assertEqual(self.row(data, "Phone")["item"]["id"],
                         ChecklistItem.objects.get(monthly_plan=self.plan, label__icontains="Phone").id)

    def test_updating_the_balance_moves_every_balance_after(self, _):
        bank = Account.objects.get(user=self.user, name="Chequing")
        self.api.patch(f"/api/statements/accounts/{bank.id}/", {"current_balance": "800.00"}, format="json")
        data = self.get()
        self.assertEqual(data["bank_now"], "800.00")
        self.assertEqual(self.row(data, "Phone")["balance_after"], "740.00")

    def test_matches_cash_flow(self, _):
        data = self.get()
        cf = self.api.get("/api/fp/cash-flow/", {"to": data["end"]}).data
        moving = [r for r in data["rows"] if r["balance_after"] is not None]
        self.assertEqual([D(r["balance_after"]) for r in moving], [D(e["balance"]) for e in cf["events"]])

    def test_ticked_payment_doesnt_move_the_balance_again(self, _):
        item = ChecklistItem.objects.get(monthly_plan=self.plan, label__icontains="Phone")
        self.api.post(f"/api/fp/checklist/{item.id}/toggle/")
        data = self.get()
        phone = self.row(data, "Phone")
        self.assertTrue(phone["ticked"])
        self.assertIsNone(phone["balance_after"])
        # The typed balance less the ticked phone bill, as Cash flow and Available show it.
        self.assertEqual(data["bank_now"], "440.00")
