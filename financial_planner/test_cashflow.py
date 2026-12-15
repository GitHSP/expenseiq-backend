from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from expenses.models import Account, MerchantRule, Statement, StatementTransaction
from .cashflow import build_cashflow
from .models import Debt, RecurringItem
from .services import refresh_average_pay


class CashFlowTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="c@example.test", username="c", password="x-Test-12345")
        self.today = date(2026, 3, 10)
        RecurringItem.objects.create(user=self.user, label="Pay", amount=Decimal("1000"), category="income",
                                     frequency="biweekly", anchor_date=date(2026, 3, 13))
        RecurringItem.objects.create(user=self.user, label="Rent", amount=Decimal("625"), due_day=15,
                                     category="fixed_expense")

    def run_flow(self, **kw):
        return build_cashflow(self.user, today=self.today, **kw)

    def test_running_balance_and_order(self):
        out = self.run_flow(days=7, balance=Decimal("100"))
        self.assertEqual([e["label"] for e in out["events"]], ["Pay (Mar 13)", "Rent"])
        self.assertEqual(out["events"][1]["balance"], Decimal("475"))
        self.assertEqual(out["end_balance"], Decimal("475"))
        self.assertEqual(out["money_in"], Decimal("1000"))
        self.assertEqual(out["money_out"], Decimal("625"))
        self.assertIsNone(out["first_short"])

    def test_date_range_starts_from_the_balance_on_that_day(self):
        out = self.run_flow(balance=Decimal("100"), start=date(2026, 3, 14), end=date(2026, 3, 31))
        self.assertEqual(out["from"], "2026-03-14")
        self.assertEqual(out["opening_balance"], Decimal("1100"))          # after the Mar 13 pay
        self.assertEqual([e["label"] for e in out["events"]], ["Rent", "Pay (Mar 27)"])
        self.assertEqual((out["lowest"], out["highest"]), (Decimal("475"), Decimal("1475")))
        self.assertEqual(out["money_in"], Decimal("1000"))

    def test_paycheque_by_paycheque(self):
        RecurringItem.objects.create(user=self.user, label="Phone", amount=Decimal("80"), due_day=11,
                                     category="fixed_expense")
        out = self.run_flow(balance=Decimal("100"), end=date(2026, 3, 31))
        first, p1, p2 = out["periods"]
        self.assertTrue(first["first"])
        self.assertEqual((first["left"], first["lowest"]), (Decimal("20"), Decimal("20")))
        self.assertEqual((p1["date"], p1["before"], p1["after"]), ("2026-03-13", Decimal("20"), Decimal("1020")))
        self.assertEqual((p1["left"], p1["lowest"], p1["highest"], p1["end"]),
                         (Decimal("395"), Decimal("395"), Decimal("1020"), "2026-03-26"))
        self.assertEqual((p2["before"], p2["after"], p2["left"]), (Decimal("395"), Decimal("1395"), Decimal("1395")))

    def test_safe_to_spend_after_each_paycheque(self):
        RecurringItem.objects.create(user=self.user, label="Phone", amount=Decimal("80"), due_day=11,
                                     category="fixed_expense")
        out = self.run_flow(balance=Decimal("100"), end=date(2026, 3, 31))
        # Lows: 20 before the first pay, 395 after it, 1395 after the second.
        self.assertEqual([p["safe"] for p in out["periods"]], [Decimal("20"), Decimal("375"), Decimal("1000")])
        kept = self.run_flow(balance=Decimal("100"), end=date(2026, 3, 31), keep=Decimal("100"))
        self.assertEqual([p["safe"] for p in kept["periods"]], [Decimal("0"), Decimal("295"), Decimal("1000")])
        self.assertEqual(kept["periods"][0]["held_for"], None)       # its own low (20) is the limit
        self.assertEqual(out["tightest"]["date"], "2026-03-11")

    def test_next_month_plans_from_the_balance_after_this_months_payment(self):
        from .services import get_or_create_month_plan
        Debt.objects.create(user=self.user, name="Loan", debt_type="loan", current_balance=Decimal("100"),
                            annual_interest_rate=Decimal("0"), minimum_payment=Decimal("80"), due_day=20)
        get_or_create_month_plan(self.user, 2026, 3)
        out = self.run_flow(balance=Decimal("100"), end=date(2026, 4, 30))
        loan = [(e["date"], e["amount"]) for e in out["events"] if e["label"].startswith("Loan")]
        # March pays 80 of the 100; April asks only for the 20 left, not 80 again.
        self.assertEqual(loan, [("2026-03-20", Decimal("-80")), ("2026-04-20", Decimal("-20"))])

    def test_safe_to_spend_is_the_same_whatever_range_is_shown(self):
        short = self.run_flow(balance=Decimal("100"), end=date(2026, 3, 14))
        long = self.run_flow(balance=Decimal("100"), end=date(2026, 5, 31))
        first = lambda out: next(p for p in out["periods"] if p["date"] == "2026-03-13")
        self.assertEqual(first(short)["safe"], first(long)["safe"])
        # The shorter range still counts the Mar 15 rent after its end.
        self.assertEqual(first(short)["lowest"], Decimal("475"))
        self.assertEqual([p["date"] for p in short["periods"]], ["2026-03-13"])

    def test_an_emis_last_payment_is_marked(self):
        Debt.objects.create(user=self.user, name="Phone EMI", debt_type="loan", current_balance=Decimal("100"),
                            annual_interest_rate=Decimal("0"), minimum_payment=Decimal("60"), due_day=20)
        from .services import get_or_create_month_plan
        get_or_create_month_plan(self.user, 2026, 3)
        out = self.run_flow(balance=Decimal("100"), end=date(2026, 5, 31))
        emi = [(e["date"], e["amount"], e["final"]) for e in out["events"] if e["label"].startswith("Phone EMI")]
        # 60 in March, the last 40 in April, then nothing.
        self.assertEqual(emi, [("2026-03-20", Decimal("-60"), False), ("2026-04-20", Decimal("-40"), True)])

    def test_a_payment_linked_to_an_rd_stops_after_its_last_deposit(self):
        from .models import Investment
        rec = RecurringItem.objects.create(user=self.user, label="RD deposit", amount=Decimal("100"), due_day=13,
                                           category="temp_payment")
        Investment.objects.create(user=self.user, kind="rd", name="Bank RD", currency="INR", start_date=date(2025, 6, 28),
                                  payment=Decimal("7000"), rate=Decimal("7"), months=12, recurring_item=rec)
        out = self.run_flow(balance=Decimal("100"), end=date(2026, 8, 31))
        rd = [(e["date"], e["final"]) for e in out["events"] if e["label"] == "RD deposit"]
        # Deposits Jun 2025 .. May 2026 (12); matures Jun 28, 2026: the Planner's last is May 13.
        self.assertEqual(rd, [("2026-03-13", False), ("2026-04-13", False), ("2026-05-13", True)])
        from .serializers import RecurringItemSerializer
        self.assertEqual(RecurringItemSerializer(rec).data["last_payment"], "2026-05-28")

    def test_a_recurring_payment_with_an_end_date(self):
        RecurringItem.objects.create(user=self.user, label="Streaming", amount=Decimal("15"), due_day=20,
                                     ends_on=date(2026, 4, 30))
        out = self.run_flow(balance=Decimal("100"), end=date(2026, 6, 30))
        self.assertEqual([(e["date"], e["final"]) for e in out["events"] if e["label"] == "Streaming"],
                         [("2026-03-20", False), ("2026-04-20", True)])

    def test_a_biweekly_bill_starts_on_its_first_payment(self):
        from .services import paydays
        bill = RecurringItem.objects.create(user=self.user, label="Savings plan", amount=Decimal("25"),
                                            category="auto_debit", frequency="biweekly", anchor_date=date(2026, 3, 16))
        self.assertEqual(paydays(bill, 2026, 3), [date(2026, 3, 16), date(2026, 3, 30)])     # not Mar 2
        pay = RecurringItem.objects.create(user=self.user, label="Job", amount=Decimal("1000"),
                                           category="income", frequency="biweekly", anchor_date=date(2026, 3, 16))
        self.assertEqual(paydays(pay, 2026, 3)[0], date(2026, 3, 2))                         # pay counts both ways

    def test_tips_dont_start_a_new_period(self):
        RecurringItem.objects.create(user=self.user, label="Tips", amount=Decimal("50"), category="income",
                                     frequency="weekly", anchor_date=date(2026, 3, 16))
        out = self.run_flow(balance=Decimal("100"), end=date(2026, 3, 26))
        self.assertEqual([p["label"] for p in out["periods"]], ["Pay (Mar 13)"])
        self.assertEqual(out["periods"][0]["in"], Decimal("100"))          # tips on Mar 16 and 23

    def test_warns_at_the_first_shortfall(self):
        RecurringItem.objects.create(user=self.user, label="Phone", amount=Decimal("80"), due_day=11,
                                     category="fixed_expense")
        out = self.run_flow(days=7, balance=Decimal("50"))
        self.assertEqual(out["first_short"]["label"], "Phone")
        self.assertEqual(out["first_short"]["date"], "2026-03-11")
        self.assertEqual(out["lowest"], Decimal("-30"))
        self.assertEqual(out["lowest_date"], "2026-03-11")

    def test_paid_by_card_and_past_dates_are_left_out(self):
        RecurringItem.objects.create(user=self.user, label="Netflix", amount=Decimal("20"), due_day=12,
                                     category="fixed_expense", paid_by_card=True)
        RecurringItem.objects.create(user=self.user, label="Gym", amount=Decimal("30"), due_day=2,
                                     category="fixed_expense")
        labels = [e["label"] for e in self.run_flow(days=7, balance=Decimal("0"))["events"]]
        self.assertNotIn("Netflix", labels)
        self.assertNotIn("Gym", labels)

    def test_debt_minimum_included_and_extra_payment_is_not(self):
        Debt.objects.create(user=self.user, name="Card", current_balance=Decimal("500"), annual_interest_rate=Decimal("20"),
                            minimum_payment=Decimal("40"), due_day=12)
        labels = [e["label"] for e in self.run_flow(days=7, balance=Decimal("0"))["events"]]
        self.assertIn("Card minimum payment", labels)
        self.assertFalse(any("EXTRA" in x for x in labels))

    def test_starts_from_the_latest_bank_statement(self):
        acc = Account.objects.create(user=self.user, name="Chequing", kind="chequing")
        Statement.objects.create(user=self.user, account=acc, filename="a.pdf", period_start=date(2026, 2, 1),
                                 period_end=date(2026, 2, 28), new_balance=Decimal("750"))
        out = self.run_flow(days=7)
        self.assertEqual(out["start_balance"], Decimal("750"))
        self.assertFalse(out["stale"])
        self.assertEqual(self.run_flow(days=7, balance=Decimal("10"))["start_balance"], Decimal("10"))

    def test_starts_from_the_balance_typed_in_less_what_was_paid_since(self):
        from django.utils import timezone
        from datetime import timedelta
        from .models import ChecklistItem, MonthlyPlan
        acc = Account.objects.create(user=self.user, name="Chequing", kind="chequing", current_balance=Decimal("900"),
                                     balance_updated_at=timezone.now() - timedelta(hours=2))
        Statement.objects.create(user=self.user, account=acc, filename="a.pdf", period_start=date(2026, 2, 1),
                                 period_end=date(2026, 2, 28), new_balance=Decimal("750"))
        plan = MonthlyPlan.objects.create(user=self.user, year=2026, month=3)
        ChecklistItem.objects.create(monthly_plan=plan, label="Phone", amount=Decimal("60"), category="fixed_expense",
                                     is_completed=True, completed_at=timezone.now())
        out = self.run_flow(days=7)
        self.assertEqual((out["balance_source"], out["start_balance"]), ("typed", Decimal("840")))   # 900 typed − 60 paid since
        self.assertFalse(out["stale"])
        self.assertEqual(self.run_flow(days=7, balance=Decimal("10"))["balance_source"], "entered")

    def test_pay_due_since_the_balance_was_typed_counts_as_received(self):
        from datetime import datetime
        from django.utils import timezone
        # Typed on Mar 11; pay (biweekly from Mar 13) lands on the 13th, not ticked; today is the 14th.
        Account.objects.create(user=self.user, name="Chequing", kind="chequing", current_balance=Decimal("200"),
                               balance_updated_at=timezone.make_aware(datetime(2026, 3, 11, 9, 0)))
        out = build_cashflow(self.user, today=date(2026, 3, 14), days=7)
        self.assertEqual(out["start_balance"], Decimal("1200"))                        # 200 + 1,000 pay
        self.assertEqual([p["date"] for p in out["typed"]["pay_since"]], ["2026-03-13"])
        # Typed after it landed: not counted twice.
        Account.objects.filter(user=self.user).update(balance_updated_at=timezone.make_aware(datetime(2026, 3, 13, 18, 0)))
        self.assertEqual(build_cashflow(self.user, today=date(2026, 3, 14), days=7)["start_balance"], Decimal("200"))

    def test_api_private_and_tolerates_bad_input(self):
        client = APIClient()
        self.assertEqual(client.get("/api/fp/cash-flow/").status_code, 401)
        client.force_authenticate(self.user)
        res = client.get("/api/fp/cash-flow/?days=abc&balance=nan")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["days"], 60)
        self.assertFalse(res.data["entered"])


class VaryingBillTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="v@example.test", username="v", password="x-Test-12345")
        acc = Account.objects.create(user=self.user, name="Chequing", kind="chequing")
        st = Statement.objects.create(user=self.user, account=acc, filename="a.pdf", period_start=date(2026, 1, 1),
                                      period_end=date(2026, 4, 30))
        for month, paid in ((1, "100"), (2, "120"), (3, "140"), (4, "160")):
            StatementTransaction.objects.create(user=self.user, statement=st, account=acc, date=date(2026, month, 5),
                                                description="POWERCO BILL", title="PowerCo", amount=-Decimal(paid))

    def test_bill_amount_is_the_average_of_recent_payments(self):
        bill = RecurringItem.objects.create(user=self.user, label="Power", amount=Decimal("1"), due_day=5,
                                            category="fixed_expense", average_from="POWERCO")
        refresh_average_pay(self.user)
        bill.refresh_from_db()
        self.assertEqual(bill.amount, Decimal("130.00"))
        self.assertEqual(bill.average_of, 4)

    def test_shared_bill_averages_the_users_share(self):
        MerchantRule.objects.create(user=self.user, match="POWERCO", treat_as="bill", share_percent=Decimal("25"))
        bill = RecurringItem.objects.create(user=self.user, label="Power", amount=Decimal("1"), due_day=5,
                                            category="fixed_expense", average_from="POWERCO")
        refresh_average_pay(self.user)
        bill.refresh_from_db()
        self.assertEqual(bill.amount, Decimal("32.50"))


class EmergencyFundLinkTests(TestCase):
    """RDs that make up the emergency fund: balance and contribution come from them."""

    def test_linked_rds_set_the_fund_and_drop_the_separate_transfer(self):
        from django.contrib.auth import get_user_model
        from .investments import emergency_fund
        from .models import EmergencyFund, Investment
        from .services import _desired_items
        user = get_user_model().objects.create_user(email="ef@example.test", username="ef", password="x-Test-12345")
        EmergencyFund.objects.create(user=user, current_balance=Decimal("0"), target_amount=Decimal("5000"),
                                     monthly_contribution=Decimal("100"))
        self.assertIn(("savings",), [k for k, _ in _desired_items(user, 2026, 3)[0]])
        for name in ("Bank A RD", "Bank B RD"):
            Investment.objects.create(user=user, kind="rd", name=name, currency="CAD", start_date=date(2026, 1, 1),
                                      payment=Decimal("200"), rate=Decimal("0"), months=12, in_emergency_fund=True)
        fund, linked = emergency_fund(user, today=date(2026, 3, 15))
        self.assertEqual(len(linked), 2)
        self.assertEqual(fund.current_balance, Decimal("1200.00"))       # 3 deposits each, no interest
        self.assertEqual(fund.monthly_contribution, Decimal("400.00"))
        self.assertNotIn(("savings",), [k for k, _ in _desired_items(user, 2026, 3)[0]])


class EmergencyFundAccountTests(TestCase):
    def test_an_investment_account_can_make_up_the_fund(self):
        from django.contrib.auth import get_user_model
        from rest_framework.test import APIClient
        from .models import EmergencyFund, Investment
        user = get_user_model().objects.create_user(email="efa@example.test", username="efa", password="x-Test-12345")
        EmergencyFund.objects.create(user=user, target_amount=Decimal("5000"))
        tfsa = Investment.objects.create(user=user, kind="portfolio", name="Test TFSA", currency="CAD",
                                         start_date=date(2026, 1, 2), payment=Decimal("60"), payment_frequency="biweekly",
                                         current_value=Decimal("500"), current_value_date=date.today())
        api = APIClient()
        api.force_authenticate(user)
        self.assertIn(tfsa.id, [c["id"] for c in api.get("/api/fp/emergency-fund/").data["can_link"]])
        res = api.patch("/api/fp/emergency-fund/", {"linked_ids": [tfsa.id]}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        tfsa.refresh_from_db()
        self.assertTrue(tfsa.in_emergency_fund)
        fund = api.get("/api/fp/emergency-fund/").data
        self.assertEqual(Decimal(fund["current_balance"]), Decimal("500.00"))
        self.assertEqual(Decimal(fund["monthly_contribution"]), Decimal("130.36"))     # 60 every 14 days: 365 / 14 x 60 / 12

        # Aurora can link it by name too.
        from assistant.tools import update_emergency_fund
        Investment.objects.filter(pk=tfsa.pk).update(in_emergency_fund=False)
        self.assertNotEqual(update_emergency_fund(user, link="Test TFSA").get("ok"), False)
        tfsa.refresh_from_db()
        self.assertTrue(tfsa.in_emergency_fund)


class EmergencyFundRateTests(TestCase):
    def test_a_rupee_rd_uses_the_rate_of_the_users_rupee_payments(self):
        from django.contrib.auth import get_user_model
        from django.core.cache import cache
        from unittest import mock
        from .investments import emergency_fund
        from .models import Investment
        user = get_user_model().objects.create_user(email="er@example.test", username="er", password="x-Test-12345")
        RecurringItem.objects.create(user=user, label="Home bill", amount=Decimal("80"), due_day=5,
                                     original_amount=Decimal("5000"), original_currency="INR")      # 62.5 per CAD
        Investment.objects.create(user=user, kind="rd", name="Home RD", currency="INR", start_date=date(2026, 1, 1),
                                  payment=Decimal("6250"), rate=Decimal("0"), months=12, in_emergency_fund=True)
        with mock.patch("financial_planner.fx._fetch"):
            fund, linked = emergency_fund(user, today=date(2026, 3, 15))
        self.assertEqual(linked[0]["value_cad"], "300.00")             # 3 x 6,250 / 62.5
        self.assertEqual(fund.monthly_contribution, Decimal("100.00"))


class EmergencyFundForecastTests(TestCase):
    def test_the_date_counts_real_deposit_dates_and_the_bonus_paycheque(self):
        from django.contrib.auth import get_user_model
        from .investments import fund_forecast
        from .models import EmergencyFund, Investment
        user = get_user_model().objects.create_user(email="eff@example.test", username="eff", password="x-Test-12345")
        RecurringItem.objects.create(user=user, label="Pay", amount=Decimal("1200"), category="income",
                                     frequency="biweekly", anchor_date=date(2026, 10, 2))     # Apr 2, 16, 30 2027
        RecurringItem.objects.create(user=user, label="Rent", amount=Decimal("1000"), category="fixed_expense", due_day=1)
        EmergencyFund.objects.create(user=user, target_amount=Decimal("2000"))
        Investment.objects.create(user=user, kind="rd", name="Savings", currency="CAD", start_date=date(2026, 12, 4),
                                  payment=Decimal("100"), payment_frequency="biweekly", rate=Decimal("0"),
                                  in_emergency_fund=True)
        f = fund_forecast(user, today=date(2026, 12, 15))
        # $100 now; 10 deposits to Apr 23 make $1,100, and April's bonus paycheque ($1,200) on Apr 30 fills it.
        self.assertEqual(f["date"], "2027-04-30")
        self.assertEqual(Decimal(f["bonus"]), Decimal("1200.00"))
        self.assertEqual(f["deposits"], 11)
        self.assertEqual(f["months"], 5)

        EmergencyFund.objects.filter(user=user).update(target_amount=Decimal("50"))
        self.assertIsNone(fund_forecast(user, today=date(2026, 12, 15)))                 # already full
