from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from .models import Debt, RecurringItem
from .paydates import before_payday, business_days_before, next_payday, pay_by
from .services import get_or_create_month_plan


class PayDateTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="pd@example.com", email="pd@example.com", password="pw-12345678")

    def test_five_business_days_skip_weekends(self):
        self.assertEqual(business_days_before(date(2026, 12, 11)), date(2026, 12, 4))   # Fri -> Fri
        self.assertEqual(business_days_before(date(2026, 12, 14)), date(2026, 12, 7))   # Mon -> Mon
        self.assertEqual(business_days_before(date(2026, 12, 3)), date(2026, 11, 26))   # into last month
        self.assertEqual(pay_by("fixed_expense", 2026, 12, 11), date(2026, 12, 11))     # bills: the due date
        self.assertEqual(pay_by("debt_min", 2026, 2, 30), business_days_before(date(2026, 2, 28)))

    def test_before_the_next_paycheque(self):
        RecurringItem.objects.create(user=self.user, label="Pay", amount=2000, category="income",
                                     frequency="biweekly", anchor_date=date(2026, 12, 18))
        # Too much to clear in December, so January has a Visa payment too.
        Debt.objects.create(user=self.user, name="Visa", debt_type="credit_card", current_balance=9000, credit_limit=10000,
                            annual_interest_rate="19.99", minimum_payment=40, due_day=6)
        RecurringItem.objects.create(user=self.user, label="Rent", amount=1200, category="fixed_expense", due_day=1)
        RecurringItem.objects.create(user=self.user, label="Phone", amount=50, category="fixed_expense", due_day=20)
        get_or_create_month_plan(self.user, 2026, 12)
        today = date(2026, 12, 20)                          # after the last pay in December
        self.assertEqual(next_payday(self.user, today), date(2027, 1, 1))
        r = before_payday(self.user, today)
        self.assertTrue(r["end_of_month"])
        labels = [i["label"] for i in r["items"]]
        # Rent (Jan 1) is due on payday, not before; the Visa's January pay-by (Dec 30) is before it.
        self.assertIn("Visa minimum payment", labels)
        self.assertFalse(any(i["label"] == "Rent" and not i["this_month"] for i in r["items"]))
        self.assertTrue(any(i["label"] == "Rent" and i["this_month"] for i in r["items"]))     # December's, still unpaid
        visa = next(i for i in r["items"] if i["label"] == "Visa minimum payment" and not i["this_month"])
        self.assertEqual(visa["pay_by"], "2026-12-30")
        # December's unpaid Phone (Dec 20) counts too: not before today, but before the payday.
        self.assertIn("Phone", labels)

    def test_payments_show_their_pay_by_date(self):
        Debt.objects.create(user=self.user, name="Visa", debt_type="credit_card", current_balance=900,
                            annual_interest_rate="19.99", minimum_payment=40, due_day=11)
        plan, _ = get_or_create_month_plan(self.user, 2026, 12)
        client = APIClient()
        client.force_authenticate(self.user)
        from .serializers import ChecklistItemSerializer
        item = plan.checklist_items.get(category="debt_min")
        self.assertEqual(ChecklistItemSerializer(item).data["pay_by"], "2026-12-04")

    def test_salary_paydays_follow_the_latest_deposit(self):
        from expenses.models import Account, Statement, StatementTransaction
        from .services import refresh_average_pay
        rec = RecurringItem.objects.create(user=self.user, label="Pay", amount=1, category="income", frequency="biweekly",
                                           anchor_date=date(2026, 10, 2), average_from="payroll acme")
        acct = Account.objects.create(user=self.user, name="Chequing", kind="chequing")
        st = Statement.objects.create(user=self.user, account=acct, filename="c.pdf",
                                      period_start=date(2026, 11, 1), period_end=date(2026, 11, 30))
        for d, amt in ((date(2026, 11, 6), "1900"), (date(2026, 11, 20), "2100")):
            StatementTransaction.objects.create(user=self.user, statement=st, account=acct, date=d, amount=Decimal(amt),
                                                description="PAYROLL ACME", title="Payroll")
        refresh_average_pay(self.user)
        rec.refresh_from_db()
        self.assertEqual((rec.amount, rec.anchor_date), (Decimal("2000.00"), date(2026, 11, 20)))
