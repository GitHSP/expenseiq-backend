from datetime import date
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.test import TestCase

from expenses.models import Account, Statement, StatementTransaction
from .models import Investment, RupeePaymentSent
from .premium_check import check, describe

TODAY = date(2026, 12, 15)


class PremiumCheckTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="pc@example.test", username="pc", password="x-Test-12345")
        self.chq = Account.objects.create(user=self.user, name="Chequing", kind="chequing")
        for m in range(9, 12):                                  # statements for Sep, Oct, Nov
            st = Statement.objects.create(user=self.user, account=self.chq, filename=f"{m}.pdf",
                                          period_start=date(2026, m, 1), period_end=date(2026, m + 1, 1) - date.resolution)
            setattr(self, f"st{m}", st)
        self.policy = Investment.objects.create(user=self.user, kind="insurance", name="Life policy", provider="Sunrise Life",
                                                currency="CAD", start_date=date(2025, 1, 10), payment=D("120"),
                                                payment_frequency="monthly")

    def pay(self, st, day, amount, text):
        StatementTransaction.objects.create(user=self.user, statement=st, account=self.chq, date=day, description=text,
                                            title=text, amount=-D(amount), kind="expense")

    def test_paid_different_missing_and_waiting(self):
        self.pay(self.st9, date(2026, 9, 11), "120.00", "SUNRISE LIFE INS PAP")
        self.pay(self.st10, date(2026, 10, 10), "135.00", "SUNRISE LIFE INS PAP")    # premium went up
        # November: nothing. December: no statement yet.
        r = check(self.user, today=TODAY, months=4)
        rows = {p["due"]: p for p in r["investments"][0]["payments"]}
        self.assertEqual(rows["2026-09-10"]["status"], "paid")
        self.assertEqual((rows["2026-10-10"]["status"], rows["2026-10-10"]["amount"]), ("different", "135.00"))
        self.assertEqual(rows["2026-11-10"]["status"], "missing")
        self.assertEqual(rows["2026-12-10"]["status"], "waiting")
        self.assertEqual(r["issues"], 1)
        lines = describe(r)
        self.assertTrue(any("2026-11-10" in x for x in lines) and any("135.00" in x for x in lines))

    def test_an_unnamed_payment_of_the_right_amount_counts_when_it_is_the_only_one(self):
        self.pay(self.st11, date(2026, 11, 12), "120.00", "PREAUTHORIZED DEBIT 99812")
        rows = {p["due"]: p["status"] for p in check(self.user, today=TODAY, months=2)["investments"][0]["payments"]}
        self.assertEqual(rows["2026-11-10"], "paid")

    def test_one_payment_never_counts_for_two_investments(self):
        Investment.objects.create(user=self.user, kind="rd", name="Bank RD", currency="CAD", start_date=date(2026, 1, 10),
                                  payment=D("120"), payment_frequency="monthly", months=24, rate=D("4"))
        self.pay(self.st11, date(2026, 11, 10), "120.00", "SUNRISE LIFE")
        r = check(self.user, today=TODAY, months=2)
        nov = [p["status"] for i in r["investments"] for p in i["payments"] if p["due"] == "2026-11-10"]
        self.assertEqual(sorted(nov), ["missing", "paid"])

    def test_rupee_investments_check_transfers_to_india(self):
        Investment.objects.create(user=self.user, kind="rd", name="RD home", currency="INR", start_date=date(2026, 1, 5),
                                  payment=D("7000"), payment_frequency="monthly", months=24, rate=D("7"))
        RupeePaymentSent.objects.create(user=self.user, month="2026-11", label="RD home", amount=D("7000"), sent_on=date(2026, 11, 3))
        r = check(self.user, today=TODAY, months=3)
        rd = next(i for i in r["investments"] if i["currency"] == "INR")
        self.assertEqual({p["due"]: p["status"] for p in rd["payments"]},
                         {"2026-10-05": "missing", "2026-11-05": "paid", "2026-12-05": "waiting"})   # this month: still time
        self.assertEqual(rd["checked_against"], "transfers")

    def test_the_ai_tool_and_api(self):
        from rest_framework.test import APIClient
        from assistant.tools import TOOL_HANDLERS, MUTATING_TOOLS
        self.assertNotIn("check_premiums", MUTATING_TOOLS)
        self.assertTrue(TOOL_HANDLERS["check_premiums"](self.user)["ok"])
        api = APIClient()
        api.force_authenticate(self.user)
        self.assertEqual(api.get("/api/fp/premium-check/").status_code, 200)
