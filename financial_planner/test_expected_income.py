from datetime import date, datetime
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from expenses.models import Account, Income, Statement, StatementTransaction

from .models import RecurringItem
from .pay_hours import HourlyPay, PayWeek

TODAY = date(2026, 12, 24)


class ExpectedIncomeTests(TestCase):
    """Dashboard, Income: the month's pay that hasn't arrived in Glacier yet."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(email="ei@example.test", username="ei", password="x-Test-12345")
        self.api = APIClient()
        self.api.force_authenticate(self.user)
        # Paydays Dec 11 and 25, each paying the two weeks up to 5 days before.
        self.pay = RecurringItem.objects.create(user=self.user, label="Pay", amount=D("1600"), category="income",
                                                frequency="biweekly", anchor_date=date(2026, 12, 11), average_from="ACME")
        # The Planner stays on planned: the hours still show here.
        HourlyPay.objects.create(user=self.user, recurring_item=self.pay, net_per_hour=D("20"), pay_delay_days=5)
        for start, h in ((date(2026, 12, 7), 40), (date(2026, 12, 14), 30)):
            PayWeek.objects.create(user=self.user, recurring_item=self.pay, week_start=start, hours=h)
        p = mock.patch("financial_planner.day_views.local_now", return_value=datetime(2026, 12, 24, 9, 0))
        p.start()
        self.addCleanup(p.stop)

    def get(self, month="2026-12"):
        r = self.api.get(f"/api/fp/expected-income/?month={month}")
        self.assertEqual(r.status_code, 200, r.data)
        return r.data

    def test_hours_or_usual_pay(self):
        d = self.get()
        self.assertEqual([(i["date"], i["amount"], i["from_hours"], i["past"]) for i in d["items"]],
                         [("2026-12-11", "1600.00", False, True), ("2026-12-25", "1400.00", True, False)])
        self.assertEqual((d["items"][1]["hours"], d["items"][1]["all_entered"], d["total"]), ("70.00", True, "3000.00"))

    def test_one_week_typed(self):
        PayWeek.objects.filter(week_start=date(2026, 12, 7)).delete()
        i = self.get()["items"][1]
        self.assertEqual((i["amount"], i["all_entered"]), ("1400.00", False))      # 30 x 20 + half of 1600

    def test_received_pay_replaces_it(self):
        Income.objects.create(user=self.user, title="ACME payroll", amount=D("900"), category="Salary", date=date(2026, 12, 10))
        self.assertEqual([i["date"] for i in self.get()["items"]], ["2026-12-25"])            # by name
        Income.objects.create(user=self.user, title="Roommate", amount=D("300"), category="Other", date=date(2026, 12, 24))
        self.assertEqual(len(self.get()["items"]), 1)                                         # not the pay
        Income.objects.create(user=self.user, title="Salary", amount=D("1420"), category="Salary", date=date(2026, 12, 24))
        self.assertEqual((self.get()["items"], self.get()["total"]), ([], "0.00"))            # by amount

    def test_statement_for_that_day_has_the_last_word(self):
        acc = Account.objects.create(user=self.user, name="Chequing", kind="chequing")
        st = Statement.objects.create(user=self.user, account=acc, filename="c.pdf", period_start=date(2026, 11, 20),
                                      period_end=date(2026, 12, 19))
        self.assertEqual(len(self.get()["items"]), 2)                 # pay never lands in this account
        StatementTransaction.objects.create(user=self.user, account=acc, statement=st, date=date(2026, 11, 27), title="ACME",
                                            description="ACME", amount=D("1500"), kind="income")
        self.assertEqual([i["date"] for i in self.get()["items"]], ["2026-12-25"])

    def test_other_accounts_statements_dont_hide_a_paycheque(self):
        def account(name, kind, start, end, title, amount, times=1):
            acc = Account.objects.create(user=self.user, name=name, kind=kind)
            st = Statement.objects.create(user=self.user, account=acc, filename=f"{name}.pdf", period_start=start, period_end=end)
            for _ in range(times):
                StatementTransaction.objects.create(user=self.user, account=acc, statement=st, date=start, title=title,
                                                    description=title, amount=D(amount), kind="income")
        RecurringItem.objects.create(user=self.user, label="Tips", amount=D("150"), category="income", frequency="weekly",
                                     anchor_date=date(2026, 12, 9))
        account("Chequing", "chequing", date(2026, 11, 1), date(2026, 11, 30), "ACME", "1500", 3)
        account("Savings", "savings", date(2026, 11, 16), date(2026, 12, 15), "INTEREST", "1")
        account("Card", "credit_card", date(2026, 11, 16), date(2026, 12, 15), "CASHBACK", "5", 5)
        self.assertEqual([i["date"][-2:] for i in self.get()["items"]], ["02", "09", "11", "16", "23", "25", "30"])

    def test_monthly_income_ended_income_and_bad_month(self):
        RecurringItem.objects.create(user=self.user, label="Side job", amount=D("200"), category="income", due_day=31)
        self.assertEqual(self.get("2027-02")["items"][-1]["date"], "2027-02-28")
        self.assertEqual(self.api.get("/api/fp/expected-income/?month=soon").status_code, 400)
        other = get_user_model().objects.create_user(email="e2@example.test", username="e2", password="x-Test-12345")
        self.api.force_authenticate(other)
        self.assertEqual(self.get()["items"], [])
