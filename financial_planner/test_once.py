"""The forecasts read each thing once, and what they hand back stays right."""
from datetime import date, timedelta
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from expenses.models import Account, Statement

from .cashflow import build_cashflow
from .models import Debt, RecurringItem
from .once import fact, reading_afresh, reading_facts
from .schedule import payments

TODAY = date(2027, 3, 20)


class OnceTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="on@example.test", username="on", password="x-Test-12345")
        RecurringItem.objects.create(user=self.user, label="Pay", amount=D("2500"), category="income",
                                     frequency="biweekly", anchor_date=date(2027, 4, 2))
        for i in range(6):
            card = Debt.objects.create(user=self.user, name=f"Card {i}", debt_type="credit_card", current_balance=D("3000"),
                                       credit_limit=D("5000"), annual_interest_rate=D("20"), minimum_payment=D("90"), due_day=10 + i)
            acc = Account.objects.create(user=self.user, name=f"Card {i}", kind="credit_card", debt=card)
            Statement.objects.create(user=self.user, account=acc, period_start=TODAY - timedelta(days=40),
                                     period_end=TODAY - timedelta(days=10), new_balance=D("3050"))

    def test_a_longer_forecast_barely_reads_more(self):
        def reads(days):
            with CaptureQueriesContext(connection) as q:
                payments(self.user, TODAY + timedelta(days=days), TODAY)
            return len(q)
        self.assertLessEqual(reads(330) - reads(60), 25)          # it was about 25 for every month

    def test_each_payment_keeps_its_own_months_balance(self):
        card = Debt.objects.get(name="Card 0")
        rows = [e for e in payments(self.user, TODAY + timedelta(days=150), TODAY) if e["debt"] and e["debt"].id == card.id]
        balances = [e["debt"].current_balance for e in rows]
        self.assertGreater(len(balances), 3)
        self.assertEqual(balances, sorted(balances, reverse=True))
        self.assertGreater(balances[0], balances[-1])

    def test_nothing_is_remembered_between_answers(self):
        RecurringItem.objects.create(user=self.user, label="Rent", amount=D("700"), category="fixed_expense", due_day=1)
        one = build_cashflow(self.user, days=60, today=TODAY)["money_out"]
        RecurringItem.objects.filter(label="Rent").update(amount=D("800"))
        self.assertEqual(build_cashflow(self.user, days=60, today=TODAY)["money_out"] - one, D("200"))

    def test_facts_are_shared_across_fresh_forecasts(self):
        calls = []
        with reading_facts():
            for _ in range(2):
                with reading_afresh():
                    fact("k", lambda: calls.append(1))
        self.assertEqual(len(calls), 1)
