from datetime import date, datetime
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from expenses.models import Account

from .cashflow import build_cashflow
from .models import RecurringItem
from .today_money import today_money


class SafeToSpendTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="pp@example.test", username="pp", password="x-Test-12345")
        RecurringItem.objects.create(user=self.user, label="Pay", amount=D("1400"), category="income", frequency="biweekly",
                                     anchor_date=date(2026, 12, 25))
        RecurringItem.objects.create(user=self.user, label="Rent", amount=D("600"), category="fixed_expense", due_day=1)
        self.bank = Account.objects.create(user=self.user, name="Chequing", kind="chequing")

    def bank_is(self, amount, *when):
        self.bank.current_balance = D(amount)
        self.bank.balance_updated_at = timezone.make_aware(datetime(*when))
        self.bank.save()

    def on(self, day, fn):
        with mock.patch("django.utils.timezone.localdate", return_value=day), \
             mock.patch("django.utils.timezone.now", return_value=timezone.make_aware(datetime(day.year, day.month, day.day, 9))):
            return fn()

    def test_payday_counts_the_pay_once(self):
        self.bank_is("300", 2026, 12, 23, 9)
        cf = self.on(date(2026, 12, 25), lambda: build_cashflow(self.user, today=date(2026, 12, 25), days=5))
        self.assertEqual(cf["end_balance"], D("1700"))

    def test_a_balance_typed_on_payday_already_has_the_pay(self):
        self.bank_is("1700", 2026, 12, 25, 8)
        cf = self.on(date(2026, 12, 25), lambda: build_cashflow(self.user, today=date(2026, 12, 25), days=5))
        self.assertEqual(cf["end_balance"], D("1700"))

    def test_upcoming_and_insights_agree(self):
        from .insights_more import forecast
        from .upcoming import build_upcoming
        day = date(2026, 12, 25)
        for amount, when, start in (("300", (2026, 12, 23, 9), "300.00"), ("1700", (2026, 12, 25, 8), "1700.00")):
            self.bank_is(amount, *when)
            up = self.on(day, lambda: build_upcoming(self.user, day))
            before_rent = [r["balance_after"] for r in up["rows"] if r["date"] < "2027-01-01" and r["balance_after"]]
            self.assertEqual((up["bank_now"], before_rent[-1] if before_rent else up["bank_now"]), (start, "1700.00"))
            f = self.on(day, lambda: forecast(self.user, day, days=5))
            self.assertEqual(D(str(f["points"][-1]["balance"])), D("1700"))

    def test_safe_to_spend_never_has_the_next_pay_in_it(self):
        self.bank_is("300", 2026, 12, 20, 9)
        t = self.on(date(2026, 12, 20), lambda: today_money(self.user, date(2026, 12, 20)))
        self.assertLessEqual(D(t["safe_to_spend"]), D("300"))
