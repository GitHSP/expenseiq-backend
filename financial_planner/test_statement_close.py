from datetime import date
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase

from expenses.models import Account, Statement, StatementTransaction

from .models import ChecklistItem, Debt, MonthlyPlan, UsageTarget
from .reminder_email import html, text
from .reminders import build_reminders
from .services import preview_next_month
from .statement_close import closing_soon, next_close
from .usage_plan import set_strategy


class StatementCloseTests(TestCase):
    """Before a statement closes: what to pay on top of the plan to be at the month's target."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(email="cl@example.test", username="cl", password="x-Test-12345")
        self.card = Debt.objects.create(user=self.user, name="Maple Card", debt_type="credit_card", current_balance=Decimal("950"),
                                        credit_limit=Decimal("1000"), annual_interest_rate=Decimal("12"),
                                        minimum_payment=Decimal("10"), due_day=5)
        self.account = Account.objects.create(user=self.user, name="Maple Visa", kind="credit_card", debt=self.card)
        self.st = Statement.objects.create(user=self.user, account=self.account, filename="m.pdf", new_balance=Decimal("950"),
                                           period_start=date(2026, 11, 22), period_end=date(2026, 12, 21))
        set_strategy(self.user, "double", date(2026, 12, 23), base=0)
        for month, target in ((date(2026, 12, 1), 95), (date(2027, 1, 1), 88)):
            UsageTarget.objects.create(user=self.user, month=month, target=target)

    def at(self, day, **kw):
        with mock.patch("django.utils.timezone.localdate", return_value=day):
            return closing_soon(self.user, day, **kw)

    def test_closing_date(self):
        self.assertEqual(next_close(date(2026, 12, 21), date(2026, 12, 21)), date(2027, 1, 21))   # not the one that just closed
        self.assertEqual(next_close(date(2026, 12, 21), date(2027, 1, 21)), date(2027, 1, 21))
        self.assertEqual(next_close(date(2027, 1, 31), date(2027, 2, 10)), date(2027, 2, 28))

    def test_next_months_payment_interest_and_target_count(self):
        today = date(2026, 12, 23)
        self.assertEqual(self.at(today), [])                       # 29 days away
        c = self.at(today, days=31)[0]
        # 950 less January's double minimum (20) = 930, plus 1% interest = 939.30; 88% is 880.
        self.assertEqual((c["date"], c["pay_by"], c["planned"], c["likely_percent"], c["target"], c["to_target"]),
                         ("2027-01-21", "2027-01-18", Decimal("20.00"), 93.9, 88, Decimal("60")))

    def test_this_months_payment_counts_only_when_due_before_it_closes(self):
        plan = MonthlyPlan.objects.create(user=self.user, year=2027, month=1)
        item = ChecklistItem.objects.create(monthly_plan=plan, label="Maple Card minimum", amount=Decimal("20"),
                                            category="debt_min", linked_debt=self.card, due_day=5)
        c = self.at(date(2027, 1, 16))[0]                          # due the 5th, still unticked: expected to be paid
        self.assertEqual((c["planned"], c["to_target"]), (Decimal("20.00"), Decimal("50")))      # interest is in already
        Debt.objects.filter(pk=self.card.pk).update(due_day=28)
        ChecklistItem.objects.filter(pk=item.pk).update(due_day=28)
        c = self.at(date(2027, 1, 16))[0]                          # due the 28th: too late for this statement
        self.assertEqual((c["planned"], c["to_target"]), (Decimal("0.00"), Decimal("70")))

    def test_usual_spending_counts_and_payments_never_change(self):
        today = date(2026, 12, 23)
        before = preview_next_month(self.user, today)["payments"]
        StatementTransaction.objects.create(user=self.user, account=self.account, statement=self.st, date=date(2026, 12, 1),
                                            title="GROCER", description="GROCER", amount=Decimal("-30"), kind="expense")
        c = self.at(today, days=31)[0]
        self.assertEqual((c["new_spending"], c["to_target"]), (Decimal("31.00"), Decimal("91")))  # 1 a day for 31 days
        self.assertEqual(preview_next_month(self.user, today)["payments"], before)

    def test_on_track_is_quiet_but_aurora_sees_it(self):
        Debt.objects.filter(pk=self.card.pk).update(current_balance=Decimal("500"))
        self.assertEqual(self.at(date(2027, 1, 16)), [])
        self.assertEqual(self.at(date(2027, 1, 16), everything=True)[0]["to_target"], Decimal("0"))
        from assistant.tools import get_card_status
        with mock.patch("django.utils.timezone.localdate", return_value=date(2027, 1, 16)), \
             mock.patch("financial_planner.day_views.local_now") as now:
            now.return_value.date.return_value = date(2027, 1, 16)
            self.assertEqual(get_card_status(self.user)["statements_closing"][0]["to_target"], "0")

    def test_email(self):
        today = date(2027, 1, 16)
        with mock.patch("django.utils.timezone.localdate", return_value=today):
            r = build_reminders(self.user, today)
        self.assertIn("Pay CA$70.00 more by Jan 18 for 88%", text(r, "https://x.test"))
        self.assertIn("target 88%", html(r, "https://x.test"))
