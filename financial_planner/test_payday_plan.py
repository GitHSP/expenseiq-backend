from datetime import date, datetime
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from expenses.models import Account

from .models import ChecklistItem, HourlyPay, MonthlyPlan, PayWeek, RecurringItem
from .payday_plan import payday_plan
from .today_money import today_money


class PaydayPlanTests(TestCase):
    """Pay every 2 weeks from Dec 25; a small second pay lands the same day."""
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="pl@example.test", username="pl", password="x-Test-12345")
        rec = lambda label, amount, category="fixed_expense", **kw: RecurringItem.objects.create(
            user=self.user, label=label, amount=D(amount), category=category, **kw)
        self.pay = rec("Pay", "1400", "income", frequency="biweekly", anchor_date=date(2026, 12, 25))
        rec("Extra job", "200", "income", frequency="biweekly", anchor_date=date(2026, 12, 25))
        rec("Phone", "60", due_day=24)
        self.net = rec("Internet", "80", due_day=28)
        rec("Streaming", "20", due_day=27, paid_by_card=True)
        rec("Rent", "900", due_day=1)
        rec("Savings", "100", "savings", due_day=26)
        rec("Car insurance", "1700", due_day=20)
        self.bank("300", 23)

    def bank(self, amount, day, hour=8):
        Account.objects.update_or_create(user=self.user, name="Chequing", kind="chequing", defaults={
            "current_balance": D(amount), "balance_updated_at": timezone.make_aware(datetime(2026, 12, day, hour))})

    def on(self, day, fn=payday_plan):
        with mock.patch("django.utils.timezone.localdate", return_value=day), \
             mock.patch("django.utils.timezone.now", return_value=timezone.make_aware(datetime(day.year, day.month, day.day, 9))):
            return fn(self.user, day)

    def adds_up(self, p):
        self.assertEqual(D(p["bank"]) + sum(D(i["amount"]) for i in p["pays"]), D(p["total"]))
        self.assertEqual(D(p["total"]) - D(p["bills_total"]) - D(p["savings_total"]), D(p["left"]))
        self.assertEqual(D(p["keep"]) + D(p["safe"]), max(D(p["left"]), D(0)))

    def test_the_coming_paycheque_from_two_days_before(self):
        p = self.on(date(2026, 12, 23))
        self.assertEqual((p["coming"], p["payday"], p["until"], p["days"]), (True, "2026-12-25", "2027-01-08", 14))
        self.assertEqual((p["bank"], p["bank_today"]), ("240.00", "300.00"))           # the phone bill goes first
        self.assertEqual([r["label"] for r in p["before_payday"]], ["Phone"])
        self.assertEqual((p["total"], p["bills_total"], p["savings_total"], p["left"]), ("1840.00", "980.00", "100.00", "760.00"))
        self.assertEqual([r["label"] for r in p["bills"]], ["Streaming", "Internet", "Rent"])    # the card one shows, uncounted
        self.adds_up(p)
        self.assertFalse(self.on(date(2026, 12, 22))["coming"])

    def test_on_payday_it_matches_home(self):
        day = date(2026, 12, 25)
        for amount, typed in (("240", 24), ("1840", 25)):                              # before the pay, and after it
            self.bank(amount, typed)
            p = self.on(day)
            self.assertEqual((p["coming"], p["from"], p["until"], p["left"]), (False, "2026-12-25", "2027-01-08", "760.00"))
            self.assertEqual(p["safe"], self.on(day, today_money)["safe_to_spend"])
            self.adds_up(p)

    def test_between_paydays_and_held_for_a_big_bill(self):
        self.bank("1600", 28)
        for day in (date(2026, 12, 28), date(2026, 12, 30), date(2027, 1, 12)):
            p = self.on(day)
            self.assertFalse(p["coming"])
            self.assertEqual(p["safe"], self.on(day, today_money)["safe_to_spend"])
            self.adds_up(p)
        RecurringItem.objects.create(user=self.user, label="Tuition", amount=D("3000"), category="fixed_expense", due_day=10)
        p = self.on(date(2026, 12, 28))
        self.assertGreater(D(p["keep"]), 0)
        self.assertGreater(p["keep_for"], p["until"])
        self.adds_up(p)

    def test_short_and_late_and_ticked(self):
        plan = MonthlyPlan.objects.create(user=self.user, year=2026, month=12)
        ChecklistItem.objects.create(monthly_plan=plan, label="Old bill", amount=D("45"), category="fixed_expense", due_day=5)
        done = ChecklistItem.objects.create(monthly_plan=plan, label="Internet", amount=D("80"), category="fixed_expense", due_day=28,
                                            recurring_item=self.net, is_completed=True,
                                            completed_at=timezone.make_aware(datetime(2026, 12, 26, 12)))
        self.bank("500", 27)
        p = self.on(date(2026, 12, 28))
        self.assertEqual([i["label"] for i in p["late"]], ["Old bill"])
        net = next(r for r in p["bills"] if r["label"] == "Internet")
        self.assertEqual((net["ticked"], net["item"]["id"]), (True, done.id))
        self.assertEqual((p["bills_total"], p["left"], p["safe"]), ("900.00", "-400.00", "0.00"))
        self.assertEqual(p["short"], {"amount": "400.00", "date": "2027-01-01"})

    def test_hours_typed_but_planned_pay_used(self):
        HourlyPay.objects.create(user=self.user, recurring_item=self.pay, net_per_hour=D("20"), source="planned")
        for d in (12, 19):
            PayWeek.objects.create(user=self.user, recurring_item=self.pay, week_start=date(2026, 12, d), hours=D("30"))
        p = self.on(date(2026, 12, 24))
        self.assertEqual(p["hours_say"], [{"label": "Pay (Dec 25)", "planned": "1400.00", "expected": "1200.00"}])
        HourlyPay.objects.update(source="expected")
        p = self.on(date(2026, 12, 24))
        self.assertEqual(p["hours_say"], [])
        self.assertIn("1200.00", [i["amount"] for i in p["pays"]])

    def test_api_and_nobody_elses(self):
        c = APIClient()
        self.assertEqual(c.get("/api/fp/payday-plan/").status_code, 401)
        c.force_authenticate(get_user_model().objects.create_user(email="n@example.test", username="n", password="x-Test-12345"))
        self.assertEqual(c.get("/api/fp/payday-plan/").data, {"payday": None})
