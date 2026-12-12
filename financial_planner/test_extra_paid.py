from datetime import date
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from .models import ChecklistItem, Debt, RecurringItem
from .services import get_or_create_month_plan, toggle_checklist_item


class ExtraPaidTests(TestCase):
    """Did I pay extra: planned vs paid per card, extra payments outside the plan, the year's total."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(email="xp@example.test", username="xp", password="x-Test-12345")
        RecurringItem.objects.create(user=self.user, label="Pay", amount=3000, category="income", due_day=1)
        self.card = Debt.objects.create(user=self.user, name="Card A", debt_type="credit_card", current_balance=D("1000"),
                                        credit_limit=D("2000"), annual_interest_rate=D("0"), minimum_payment=D("100"), due_day=20)
        self.api = APIClient()
        self.api.force_authenticate(self.user)
        self.today = date(2026, 12, 12)
        p = mock.patch("financial_planner.day_views.local_now",
                       return_value=__import__("datetime").datetime(2026, 12, 12, 9, 0))
        p.start()
        self.addCleanup(p.stop)
        with mock.patch("django.utils.timezone.localdate", return_value=self.today):
            self.plan, _ = get_or_create_month_plan(self.user, 2026, 12)
        self.item = ChecklistItem.objects.get(monthly_plan=self.plan, linked_debt=self.card)

    def test_planned_paid_and_extra(self):
        data = self.api.get("/api/fp/extra-paid/").data
        row = data["debts"][0]
        self.assertEqual((row["name"], row["paid"], row["extra"], row["still_to_pay"]),
                         ("Card A", "0.00", "0.00", str(self.item.amount)))
        # Ticked at more than planned: the difference is extra.
        toggle_checklist_item(self.item, paid=self.item.amount + D("30"))
        row = self.api.get("/api/fp/extra-paid/").data["debts"][0]
        self.assertEqual(row["extra"], "30.00")
        self.assertEqual(row["still_to_pay"], "0.00")
        # Paid extra outside the plan: the balance comes down and it counts as extra.
        before = Debt.objects.get(pk=self.card.pk).current_balance
        res = self.api.post("/api/fp/extra-paid/", {"debt_id": self.card.id, "amount": "100", "note": "good week"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(Debt.objects.get(pk=self.card.pk).current_balance, before - D("100"))
        row = res.data["debts"][0]
        self.assertEqual(row["extra"], "130.00")
        self.assertEqual(res.data["this_year"]["extra"], "130.00")
        self.assertIsNone(row["check"])                       # no card statements to check against
        # Undo puts it back.
        x = next(i for i in row["items"] if i["kind"] == "extra")
        self.assertEqual(self.api.delete(f"/api/fp/extra-paid/{x['id']}/").status_code, 200)
        self.assertEqual(Debt.objects.get(pk=self.card.pk).current_balance, before)

    def test_extra_payment_survives_the_planner_refresh(self):
        from .services import sync_current_month
        self.api.post("/api/fp/extra-paid/", {"debt_id": self.card.id, "amount": "50"}, format="json")
        with mock.patch("django.utils.timezone.localdate", return_value=self.today):
            sync_current_month(self.user)
        self.assertEqual(self.api.get("/api/fp/extra-paid/").data["extra"], "50.00")

    def test_bad_input_and_privacy(self):
        self.assertEqual(self.api.post("/api/fp/extra-paid/", {"debt_id": self.card.id, "amount": "-5"}, format="json").status_code, 400)
        self.assertEqual(self.api.post("/api/fp/extra-paid/", {"debt_id": self.card.id, "amount": "abc"}, format="json").status_code, 400)
        self.assertEqual(self.api.post("/api/fp/extra-paid/", {"debt_id": self.card.id, "amount": "5", "paid_on": "2099-01-01"},
                                       format="json").status_code, 400)
        other = get_user_model().objects.create_user(email="xo@example.test", username="xo", password="x-Test-12345")
        api = APIClient()
        api.force_authenticate(other)
        self.assertEqual(api.post("/api/fp/extra-paid/", {"debt_id": self.card.id, "amount": "5"}, format="json").status_code, 400)
        self.assertEqual(APIClient().get("/api/fp/extra-paid/").status_code, 401)

    def test_aurora(self):
        from assistant.tools import add_extra_payment, get_extra_paid
        r = add_extra_payment(self.user, "Card A", 25)
        self.assertTrue(r["ok"], r)
        self.assertEqual(get_extra_paid(self.user)["extra"], "25.00")
