from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase

from expenses.card_debts import sync_debt
from expenses.models import Account, Statement, StatementTransaction

from .extra_paid import ExtraPayment, extra_summary
from .models import ChecklistItem, Debt, MonthlyPlan


class StatementCheckTests(TestCase):
    """A new card statement against the Planner's expected balance: how much lower
    (or higher), and why (paid over the plan, spending)."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(email="sc@example.test", username="sc", password="x-Test-12345")
        self.debt = Debt.objects.create(user=self.user, name="Maple Card", current_balance=Decimal("1000.00"),
                                        annual_interest_rate=Decimal("20"), minimum_payment=Decimal("40"), due_day=12)
        self.card = Account.objects.create(user=self.user, name="Maple Visa", kind="credit_card", debt=self.debt,
                                           debt_synced_through=date.today() - timedelta(days=60))
        self.end = date.today() - timedelta(days=3)
        self.start = self.end - timedelta(days=29)
        plan = MonthlyPlan.objects.create(user=self.user, year=self.end.year, month=self.end.month)
        ChecklistItem.objects.create(monthly_plan=plan, label="Pay Maple", amount=Decimal("100.00"), due_day=self.end.day,
                                     category="debt_min", linked_debt=self.debt)

    def statement(self, new_balance, paid, spent):
        st = Statement.objects.create(user=self.user, account=self.card, filename="m.pdf", period_start=self.start,
                                      period_end=self.end, new_balance=Decimal(new_balance))
        for amount, title in ((paid, "PAYMENT THANK YOU"), (f"-{spent}", "GROCER")):
            StatementTransaction.objects.create(user=self.user, account=self.card, statement=st, date=self.end - timedelta(days=5),
                                                title=title, description=title, amount=Decimal(amount), kind="expense")
        return st

    def test_lower_than_expected_says_why(self):
        self.statement("700.00", "340.00", "40.00")
        r = sync_debt(self.card)
        c = r["check"]
        self.assertTrue(c["lower"])
        self.assertEqual((c["expected"], c["actual"], c["difference"]), ("916.67", "700.00", "216.67"))
        self.assertEqual((c["last"], c["expected_interest"]), ("1000.00", "16.67"))       # 1000 - 100 planned + a month at 20%
        self.assertEqual((c["extra_paid"], c["new_extra"]), ("240.00", "240.00"))
        self.assertIn("Maple Card came down $216.67 more than the Planner expected", c["text"])
        self.assertIn("$240.00 more than the Planner's $100.00", c["text"])
        s = extra_summary(self.user, date.today())
        self.assertEqual(s["statements"][0]["difference"], "216.67")
        self.assertGreaterEqual(float(s["this_year"]["extra"]), 240.0 if self.end.year == date.today().year else 0)

    def test_extra_already_noted_isnt_counted_twice(self):
        ExtraPayment.objects.create(user=self.user, debt=self.debt, amount=Decimal("200.00"), paid_on=self.end - timedelta(days=6))
        self.statement("700.00", "340.00", "40.00")
        c = sync_debt(self.card)["check"]
        self.assertEqual((c["extra_paid"], c["new_extra"]), ("240.00", "40.00"))

    def test_higher_and_agreeing_statements(self):
        self.statement("1080.00", "100.00", "180.00")
        c = sync_debt(self.card)["check"]
        self.assertFalse(c["lower"])
        self.assertIn("$163.33 higher than the Planner expected", c["text"])
        self.assertIn("$180.00 of purchases went on it", c["text"])
        self.assertIn("the card went up $80.00", c["text"])

    def test_interest_fees_and_purchases_apart(self):
        st = self.statement("1085.00", "100.00", "50.00")
        for title, amount in (("PURCHASE INTEREST", "-110.00"), ("ANNUAL FEE", "-25.00")):
            StatementTransaction.objects.create(user=self.user, account=self.card, statement=st, date=self.end,
                                                title=title, description=title, amount=Decimal(amount), kind="skipped")
        c = sync_debt(self.card)["check"]
        self.assertEqual((c["purchases"], c["interest"], c["fees"], c["change"]), ("50.00", "110.00", "25.00", "85.00"))
        self.assertIn("$50.00 of purchases, $110.00 of interest and $25.00 of fees went on it", c["text"])
        st.previous_balance = Decimal("990.00")                              # the printed figures win
        st.save()
        c = extra_summary(self.user, date.today())["statements"][0]
        self.assertEqual((c["last"], c["change"]), ("990.00", "95.00"))
        self.assertEqual(c["expected"], "906.50")                            # 990 - 100 + 16.50

    def test_the_planner_balance_doesnt_matter(self):
        self.debt.current_balance = Decimal("870.00")                        # whatever it was typed in as
        self.debt.save()
        self.statement("1080.00", "100.00", "180.00")
        self.assertEqual(sync_debt(self.card)["check"]["difference"], "-163.33")

    def test_no_split_without_the_statement(self):
        st = self.statement("1085.00", "100.00", "185.00")
        sync_debt(self.card)
        st.delete()                                                          # no split without the statement
        c = extra_summary(self.user, date.today())["statements"][0]
        self.assertIsNone(c["interest"])
        self.assertIn("$185.00 of spending, fees and interest", c["text"])

    def test_no_check_when_it_matches_or_on_a_relink(self):
        self.statement("916.70", "100.00", "16.70")           # only the interest the Planner expected
        self.assertIsNone(sync_debt(self.card)["check"])
        self.debt.current_balance = Decimal("500")
        self.debt.save()
        self.card.debt_synced_through = None
        self.card.save()
        self.assertIsNone(sync_debt(self.card, force=True)["check"])

    def test_accounts_list_shows_it(self):
        self.statement("700.00", "340.00", "40.00")
        sync_debt(self.card)
        from rest_framework.test import APIClient
        client = APIClient()
        client.force_authenticate(self.user)
        rows = client.get("/api/statements/accounts/").data["accounts"]
        self.assertIn("came down $216.67", rows[0]["statement_check"]["text"])
