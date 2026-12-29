from datetime import date
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from expenses.models import Expense

from .models import RecurringItem
from .widget import WidgetKey, build_widget


class WidgetTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="wg@example.test", username="wg", password="x-Test-12345")
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def test_summary(self):
        RecurringItem.objects.create(user=self.user, label="Pay", amount=Decimal("2000"), category="income",
                                     frequency="biweekly", anchor_date=date(2026, 3, 13))
        RecurringItem.objects.create(user=self.user, label="Rent", amount=Decimal("900"), due_day=15, category="fixed_expense")
        RecurringItem.objects.create(user=self.user, label="Phone", amount=Decimal("60"), due_day=20, category="fixed_expense")
        Expense.objects.create(user=self.user, title="Lunch", amount=Decimal("40"), category="Food & Dining", date=date(2026, 3, 5))
        Expense.objects.create(user=self.user, title="Dinner", amount=Decimal("25"), category="Food & Dining", date=date(2026, 2, 4))
        Expense.objects.create(user=self.user, title="Later", amount=Decimal("99"), category="Food & Dining", date=date(2026, 2, 20))
        w = build_widget(self.user, today=date(2026, 3, 10))
        self.assertEqual(w["payday"], {"date": "2026-03-13", "days": 3, "amount": "2000.00"})
        self.assertEqual([b["label"] for b in w["bills"]][:2], ["Rent", "Phone"])
        self.assertEqual(w["spent"], {"month": "40.00", "last_month_so_far": "25.00"})   # Feb 1-10 only
        large = w["view"]["large"]
        self.assertEqual(large[0], {"t": "head", "left": "GLACIER", "right": "Tue, Mar 10"})
        rows = [p for p in large if p["t"] == "row"]
        self.assertEqual([(r["left"], r["mid"], r["right"]) for r in rows[:3]],
                         [("Pay", "Fri 13", "+$2,000"), ("Rent", "Sun 15", "−$900"), ("Phone", "Mar 20", "−$60")])
        self.assertEqual(len([p for p in w["view"]["medium"] if p["t"] == "row"]), 3)

        look = w["look"]
        items = [p for p in look["large"] if p["t"] == "item"]
        self.assertEqual([(r["date"], r["name"], r["amount"], r["tone"]) for r in items[:3]],
                         [("Fri 13", "Pay", "+$2,000.00", "pos"), ("Sun 15", "Rent", "$900.00", "text"),
                          ("Mar 20", "Phone", "$60.00", "text")])
        self.assertEqual(look["large"][-1]["amount"], "$40.00")
        self.assertEqual(look["large"][-1]["note"], "Last month by now $25")
        self.assertEqual(len(look["medium"][0]["right"]), 3)
        self.assertEqual(look["medium"][0]["left"][-1]["text"], "$2,000.00 · Fri 13")

    def test_nothing_set_up_still_draws(self):
        look = build_widget(self.user, today=date(2026, 3, 10))["look"]
        self.assertEqual(look["small"][-1], {"t": "label", "text": "Nothing due in the next month"})

    def test_day_is_the_users_not_the_servers(self):
        from datetime import datetime
        with mock.patch("financial_planner.day_views.local_now", return_value=datetime(2026, 3, 10, 21, 0)):
            self.assertEqual(build_widget(self.user)["today"], "2026-03-10")

    def test_key_reads_only_the_widget_and_can_be_replaced_or_turned_off(self):
        anon = APIClient()
        self.assertEqual(anon.get("/api/fp/widget/").status_code, 401)
        key = self.client.post("/api/fp/widget/key/").data["key"]
        self.assertFalse(WidgetKey.objects.filter(key_hash=key).exists())          # only the hash is kept
        r = anon.get("/api/fp/widget/", HTTP_X_WIDGET_KEY=key)
        self.assertEqual(r.status_code, 200)
        self.assertIn("balance", r.data)
        self.assertIsNotNone(self.client.get("/api/fp/widget/key/").data["last_used"])
        # The key doesn't log in anywhere else.
        self.assertEqual(anon.get("/api/fp/recurring/", HTTP_X_WIDGET_KEY=key).status_code, 401)
        new = self.client.post("/api/fp/widget/key/").data["key"]
        self.assertEqual(anon.get("/api/fp/widget/", HTTP_X_WIDGET_KEY=key).status_code, 401)
        self.client.delete("/api/fp/widget/key/")
        self.assertEqual(anon.get("/api/fp/widget/", HTTP_X_WIDGET_KEY=new).status_code, 401)
