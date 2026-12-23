from datetime import date, datetime, timezone as tz
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase

from expenses.models import Account, Statement, StatementTransaction

from .card_forecast import card_forecast
from .models import ChecklistItem, Debt, UsageTarget
from .reminders import build_reminders
from .services import preview_next_month
from .usage_plan import card_status, set_strategy

TODAY = date(2026, 12, 23)


class CardForecastTests(TestCase):
    """The likely end of this month and next: the Planner's figure plus usual card spending."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(email="cf@example.test", username="cf", password="x-Test-12345")
        self.card = Debt.objects.create(user=self.user, name="Maple Card", debt_type="credit_card", current_balance=Decimal("850"),
                                        credit_limit=Decimal("1000"), annual_interest_rate=Decimal("0"),
                                        minimum_payment=Decimal("10"), due_day=5)
        self.account = Account.objects.create(user=self.user, name="Maple Visa", kind="credit_card", debt=self.card)
        set_strategy(self.user, "double", TODAY, base=0)
        for month, target in ((date(2026, 12, 1), 90), (date(2027, 1, 1), 87)):
            UsageTarget.objects.create(user=self.user, month=month, target=target)
        patcher = mock.patch("django.utils.timezone.localdate", return_value=TODAY)
        patcher.start()
        self.addCleanup(patcher.stop)

    def statement(self, start, end, rows):
        st = Statement.objects.create(user=self.user, account=self.account, filename="m.pdf", period_start=start,
                                      period_end=end, new_balance=Decimal("850"))
        for amount, title, kind in rows:
            StatementTransaction.objects.create(user=self.user, account=self.account, statement=st, date=end, title=title,
                                                description=title, amount=Decimal(amount), kind=kind)

    def two_statements(self):
        # 60 days, 120 net of the refund: 2 a day. Interest and the payments aren't spending.
        self.statement(date(2026, 10, 25), date(2026, 11, 23), [("-70", "GROCER", "expense"), ("-30", "INTEREST CHARGES", "expense"),
                                                               ("200", "PAYMENT THANK YOU", "expense")])
        self.statement(date(2026, 11, 24), date(2026, 12, 23), [("-60", "GROCER", "expense"), ("10", "GROCER REFUND", "expense"),
                                                               ("100", "FROM BANK", "transfer")])

    def test_usual_spending_is_added_and_warns_over_the_target(self):
        self.two_statements()
        f = card_forecast(self.user, TODAY)
        this, then = f["this_month"], f["next_month"]
        self.assertEqual((this["new_spending"], this["balance"], this["usage"], this["over_target"]), ("16.00", "866.00", 86.6, False))
        # January: 850 - 20 (double minimum) = 830, plus 39 days at 2 = 908, over 87% by 38.
        self.assertEqual((then["planned_usage"], then["new_spending"], then["usage"], then["over_by"]), (83.0, "78.00", 90.8, "38"))
        self.assertEqual([w["month"] for w in f["warnings"]], ["2027-01"])
        self.assertEqual(build_reminders(self.user, TODAY)["cards_over"], f["warnings"])
        self.assertEqual(card_status(self.user, TODAY)["with_usual_spending"], f)

    def test_payments_stay_the_same(self):
        before = preview_next_month(self.user, TODAY)
        self.two_statements()
        after = preview_next_month(self.user, TODAY)
        self.assertIsNone(before["card_usage"]["expected"])
        self.assertIsNotNone(after["card_usage"]["expected"])
        for k in ("payments", "extras", "payments_total", "left_over"):
            self.assertEqual(before[k], after[k])

    def test_counts_from_the_last_statement_or_the_typed_balance(self):
        from activity.models import ActivityLog
        self.statement(date(2026, 11, 14), date(2026, 12, 13), [("-60", "GROCER", "expense")])
        self.assertEqual(card_forecast(self.user, TODAY)["this_month"]["new_spending"], "36.00")     # 18 days at 2
        log = ActivityLog.objects.create(user=self.user, area="debt", object_id=self.card.id, action="updated", source="app",
                                         title="Maple Card", changes=[{"field": "current_balance"}])
        ActivityLog.objects.filter(pk=log.pk).update(created_at=datetime(2026, 12, 21, 17, tzinfo=tz.utc))
        self.assertEqual(card_forecast(self.user, TODAY)["this_month"]["new_spending"], "20.00")     # 10 days

    def test_same_purchase_twice_counts_but_an_overlapping_statement_doesnt(self):
        coffees = [("-15", "COFFEE", "expense"), ("-15", "COFFEE", "expense")]
        self.statement(date(2026, 11, 24), date(2026, 12, 23), coffees)
        self.assertEqual(card_forecast(self.user, TODAY)["this_month"]["new_spending"], "8.00")      # 30 over 30 days
        self.statement(date(2026, 11, 24), date(2026, 12, 23), coffees)
        self.assertEqual(card_forecast(self.user, TODAY)["this_month"]["new_spending"], "8.00")

    def test_no_recent_statements_no_guess(self):
        self.statement(date(2026, 5, 1), date(2026, 5, 31), [("-600", "GROCER", "expense")])
        f = card_forecast(self.user, TODAY)
        self.assertEqual(f, {"this_month": None, "next_month": None, "warnings": []})
        self.assertFalse(ChecklistItem.objects.exists())           # looking doesn't create a plan
