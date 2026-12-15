from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from .investments import add_months, months_between, summarize
from .models import Debt, Investment, InvestmentPayment, RecurringItem


def make_user(email="inv@example.test"):
    return get_user_model().objects.create_user(email=email, username=email.split("@")[0], password="x-Test-12345")


class InvestmentMathTests(TestCase):
    def setUp(self):
        self.user = make_user()

    def make(self, **kw):
        return Investment.objects.create(user=self.user, **kw)

    def test_month_helpers(self):
        self.assertEqual(months_between(date(2026, 1, 15), date(2026, 3, 14)), 1)
        self.assertEqual(months_between(date(2026, 1, 15), date(2026, 3, 15)), 2)
        self.assertEqual(months_between(date(2026, 5, 1), date(2026, 3, 1)), 0)
        self.assertEqual(add_months(date(2026, 1, 31), 1), date(2026, 2, 28))

    def test_rd_matches_bank_quarterly_compounding(self):
        # ₹1,000 a month for 12 months at 7%, compounded quarterly.
        rd = self.make(kind="rd", name="RD", currency="INR", start_date=date(2025, 1, 5),
                       payment=Decimal("1000"), rate=Decimal("7"), months=12)
        s = summarize(rd, today=date(2025, 6, 10))
        self.assertEqual(s["calculated_maturity"], "12462.13")
        self.assertEqual(s["payments_made"], 6)                    # Jan..Jun
        self.assertEqual(s["still_to_pay"], "6000.00")
        self.assertEqual(s["maturity_date"], "2026-01-05")
        self.assertGreater(Decimal(s["value_now"]), Decimal("6000"))
        later = summarize(rd, today=date(2026, 2, 1))
        self.assertTrue(later["matured"])
        self.assertEqual(later["worth"], later["maturity"])

    def test_rd_quoted_maturity_wins(self):
        rd = self.make(kind="rd", name="RD", currency="INR", start_date=date(2025, 1, 5),
                       payment=Decimal("1000"), rate=Decimal("7"), months=12, maturity_value=Decimal("12500"))
        self.assertEqual(summarize(rd, today=date(2025, 2, 1))["maturity"], "12500.00")

    def test_rd_biweekly_and_weekly_deposits(self):
        rd = self.make(kind="rd", name="TFSA", start_date=date(2026, 1, 1), payment=Decimal("100"),
                       payment_frequency="biweekly", rate=Decimal("0"), months=12)
        s = summarize(rd, today=date(2026, 2, 1))
        self.assertEqual(s["payments_made"], 3)                    # Jan 1, 15, 29
        self.assertEqual(s["payments_total"], 27)                  # Jan 1, 2026 to Dec 31, 2026
        self.assertEqual(s["maturity"], "2700.00")
        rd.payment_frequency = "weekly"
        s = summarize(rd, today=date(2026, 2, 1))
        self.assertEqual(s["payments_made"], 5)
        self.assertEqual(s["payments_total"], 53)

    def test_rd_weekly_interest_is_close_to_monthly(self):
        # About the same money in over the year, so about the same interest.
        weekly = summarize(self.make(kind="rd", name="W", start_date=date(2026, 1, 1), payment=Decimal("100"),
                                     payment_frequency="weekly", rate=Decimal("6"), compounding="monthly",
                                     months=12), today=date(2026, 1, 2))
        interest = Decimal(weekly["interest"])
        self.assertGreater(interest, Decimal("150"))
        self.assertLess(interest, Decimal("190"))

    def test_rd_without_an_end_date(self):
        rd = self.make(kind="rd", name="Wealthsimple", start_date=date(2026, 1, 1), payment=Decimal("50"),
                       payment_frequency="weekly", rate=Decimal("0"))
        s = summarize(rd, today=date(2026, 1, 29))
        self.assertEqual(s["payments_made"], 5)
        self.assertEqual(s["worth"], "250.00")
        self.assertIsNone(s["maturity"])
        self.assertIsNone(s["still_to_pay"])
        self.assertFalse(s["matured"])

    def test_rd_balance_from_the_app_replaces_the_estimate(self):
        rd = self.make(kind="rd", name="Wealthsimple", start_date=date(2026, 1, 1), payment=Decimal("50"),
                       payment_frequency="weekly", rate=Decimal("0"),
                       current_value=Decimal("1000"), current_value_date=date(2026, 1, 15))
        s = summarize(rd, today=date(2026, 1, 29))
        self.assertEqual(s["value_now"], "1100.00")                # + Jan 22 and Jan 29
        self.assertEqual(s["paid_so_far"], "250.00")
        self.assertEqual(s["value_basis"], "statement")

    def test_insurance_estimate_and_statement_value(self):
        pol = self.make(kind="insurance", name="UL", currency="CAD", start_date=date(2020, 3, 1),
                        payment=Decimal("100"), payment_frequency="monthly", rate=Decimal("0"),
                        paying_years=10, term_years=20)
        s = summarize(pol, today=date(2026, 2, 15))
        self.assertEqual(s["payments_made"], 72)                   # Mar 2020 .. Feb 2026
        self.assertEqual(s["paid_so_far"], "7200.00")
        self.assertEqual(s["payments_left"], 48)
        self.assertEqual(s["projected_maturity"], "12000.00")      # 0%: just the premiums
        self.assertEqual(s["value_basis"], "estimate")
        self.assertEqual(s["maturity_date"], "2040-03-01")

        pol.current_value, pol.current_value_date, pol.rate = Decimal("5000"), date(2026, 2, 1), Decimal("0")
        s = summarize(pol, today=date(2026, 2, 15))
        self.assertEqual(s["value_basis"], "statement")
        self.assertEqual(s["worth"], "5000.00")
        self.assertEqual(s["projected_maturity"], "9800.00")       # 5,000 + 48 more premiums

    def test_insurance_growth(self):
        pol = self.make(kind="insurance", name="Endow", currency="INR", start_date=date(2020, 1, 1),
                        payment=Decimal("12000"), payment_frequency="yearly", rate=Decimal("5"),
                        paying_years=1, term_years=2)
        s = summarize(pol, today=date(2020, 6, 1))
        self.assertAlmostEqual(float(s["projected_maturity"]), 12000 * 1.05 ** 2, delta=0.05)

    def test_chit_prized_with_deposit(self):
        chit = self.make(kind="chit", name="KSFE", currency="INR", start_date=date(2026, 1, 10),
                         payment=Decimal("5000"), months=20, chit_value=Decimal("100000"),
                         prized=True, prized_date=date(2026, 3, 10), prize_amount=Decimal("80000"),
                         deposit_where="chit_company", deposit_amount=Decimal("80000"),
                         deposit_rate=Decimal("7.3"), deposit_start=date(2026, 3, 10))
        for month, amount in ((1, 4200), (2, 4300), (3, 4500)):
            InvestmentPayment.objects.create(investment=chit, date=date(2026, month, 10), amount=Decimal(amount))
        s = summarize(chit, today=date(2026, 4, 9))
        self.assertEqual(s["paid_so_far"], "13000.00")
        self.assertEqual(s["payments_left"], 17)
        self.assertEqual(s["per_month_estimate"], "4333.33")
        self.assertEqual(s["still_to_pay"], "79666.67")            # rising from 4,333 to the full 5,000
        self.assertEqual(s["last_instalment"], "5000.00")
        # Set instalments 3 × 5,000 = 15,000; paid 13,000 after the share.
        self.assertEqual((s["set_so_far"], s["share_so_far"], s["share_pct_so_far"]), ("15000.00", "2000.00", "13.3"))
        self.assertEqual((s["profit_so_far"], s["profit_so_far_pct"]), ("2480.00", "19.1"))   # share + interest
        self.assertEqual(s["bid_discount"], "20000.00")
        # The end result is the share, plus the interest, less the discount.
        self.assertEqual(Decimal(s["net_result"]), Decimal(s["share_at_end"]) + Decimal(s["deposit_interest_at_end"]) - Decimal("20000"))
        self.assertLess(float(s["yearly_return"]), 0)              # 92,667 in, 88,288 back
        self.assertEqual(s["months_behind"], 0)
        self.assertEqual(s["deposit_interest_so_far"], "480.00")   # 80,000 × 7.3% × 30 days
        self.assertEqual(s["end_date"], "2027-08-10")
        self.assertEqual(Decimal(s["worth"]), Decimal("80480.00") - Decimal("79666.67"))

    def test_chit_not_prized_counts_paid_in(self):
        chit = self.make(kind="chit", name="Chit", currency="INR", start_date=date(2026, 1, 10),
                         payment=Decimal("5000"), months=10, chit_value=Decimal("50000"))
        InvestmentPayment.objects.create(investment=chit, date=date(2026, 1, 10), amount=Decimal("4000"))
        s = summarize(chit, today=date(2026, 3, 15))
        self.assertEqual(s["worth"], "4000.00")
        self.assertEqual(s["months_behind"], 2)
        self.assertEqual(s["still_to_pay"], "41000.00")            # 9 more, rising from 4,000 to 5,000
        self.assertGreater(float(s["yearly_return"]), 0)           # 45,000 in, 50,000 back


class InvestmentApiTests(TestCase):
    def setUp(self):
        self.user = make_user()
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def test_create_log_payments_and_net_worth(self):
        res = self.client.post("/api/fp/investments/", {
            "kind": "chit", "name": "Chit", "currency": "inr", "start_date": "2026-01-10",
            "payment": "5000", "months": 10, "chit_value": "50000"}, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["currency"], "INR")
        pk = res.data["id"]
        res = self.client.post(f"/api/fp/investments/{pk}/payments/", {"date": "2026-01-10", "amount": "4100"},
                               format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["summary"]["paid_so_far"], "4100.00")
        pay_id = res.data["payments"][0]["id"]
        res = self.client.patch(f"/api/fp/investments/{pk}/payments/{pay_id}/", {"amount": "4200"}, format="json")
        self.assertEqual(res.data["summary"]["paid_so_far"], "4200.00")

        Debt.objects.create(user=self.user, name="Card", debt_type="credit_card", current_balance=Decimal("500"),
                            annual_interest_rate=Decimal("20"),
                            minimum_payment=Decimal("25"))
        res = self.client.get("/api/fp/net-worth/")
        self.assertEqual(res.data["investments"][0]["worth"], "4200.00")
        self.assertEqual(res.data["investments"][0]["currency"], "INR")
        self.assertEqual(res.data["debts"][0]["balance"], "500.00")

        res = self.client.delete(f"/api/fp/investments/{pk}/payments/{pay_id}/")
        self.assertEqual(res.data["payments"], [])

    def test_validation_and_privacy(self):
        res = self.client.post("/api/fp/investments/", {"kind": "fd", "name": "FD", "currency": "INR",
                                                         "start_date": "2026-01-01", "payment": "1000"}, format="json")
        self.assertEqual(res.status_code, 400)                     # no tenure
        other = make_user("other@example.test")
        rec = RecurringItem.objects.create(user=other, label="x", amount=1)
        res = self.client.post("/api/fp/investments/", {"kind": "rd", "name": "RD", "currency": "INR", "months": 12,
                                                         "start_date": "2026-01-01", "payment": "1000",
                                                         "recurring_item": rec.id}, format="json")
        self.assertEqual(res.status_code, 400)
        inv = Investment.objects.create(user=other, kind="rd", name="Theirs", start_date=date(2026, 1, 1),
                                        payment=1, months=1)
        self.assertEqual(self.client.get(f"/api/fp/investments/{inv.id}/").status_code, 404)
        self.assertEqual(self.client.post(f"/api/fp/investments/{inv.id}/payments/",
                                          {"date": "2026-01-01", "amount": "1"}).status_code, 404)


class AveragePayTests(TestCase):
    def setUp(self):
        from expenses.models import Account, Statement, StatementTransaction
        self.user = make_user()
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        acc = Account.objects.create(user=self.user, name="Chequing", kind="chequing")
        st = Statement.objects.create(user=self.user, account=acc, filename="s.pdf",
                                      period_start=date(2026, 8, 1), period_end=date(2026, 9, 30),
                                      new_balance=Decimal("1500"))
        for i, amt in enumerate((900, 1000, 1100, 1200, 1300)):          # the oldest drops out
            StatementTransaction.objects.create(user=self.user, statement=st, account=acc,
                                                date=date(2026, 8, 1 + i * 7), description="PAYROLL DEP ACME CO",
                                                title="Acme pay", amount=Decimal(amt), kind="income")

    def test_average_of_last_four_deposits(self):
        res = self.client.post("/api/fp/recurring/", {"label": "Pay", "amount": "1", "category": "income",
                                                       "frequency": "biweekly", "anchor_date": "2026-10-02",
                                                       "average_from": "acme"}, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        rec = RecurringItem.objects.get(pk=res.data["id"])
        self.assertEqual(rec.amount, Decimal("1150.00"))
        self.assertEqual(rec.average_of, 4)

    def test_net_worth_bank_balance(self):
        res = self.client.get("/api/fp/net-worth/")
        self.assertEqual(res.data["banks"][0]["balance"], "1500.00")
        self.assertEqual(res.data["banks"][0]["as_of"], "2026-09-30")


class InsuranceCostTests(TestCase):
    def test_yearly_cost_and_surrender_charge(self):
        user = make_user("cost@example.test")
        pol = Investment.objects.create(user=user, kind="insurance", name="UL", currency="CAD",
                                        start_date=date(2020, 1, 1), payment=Decimal("100"), rate=Decimal("0"),
                                        term_years=7, current_value=Decimal("4000"),
                                        current_value_date=date(2026, 1, 1), yearly_cost=Decimal("360"),
                                        surrender_charge=Decimal("4500"))
        s = summarize(pol, today=date(2026, 1, 15))
        self.assertEqual(s["value_now"], "4000.00")
        self.assertEqual(s["surrender_value"], "0.00")              # the charge is more than the fund
        self.assertEqual(s["worth"], "0.00")
        self.assertEqual(s["projected_maturity"], "4840.00")       # + 12 × (100 premium − 30 cost)
        pol.surrender_charge = Decimal("1000")
        self.assertEqual(summarize(pol, today=date(2026, 1, 15))["worth"], "3000.00")
        pol.surrender_charge = None
        self.assertEqual(summarize(pol, today=date(2026, 1, 15))["worth"], "4000.00")

    def test_expected_value_points(self):
        user = make_user("exp@example.test")
        pol = Investment.objects.create(user=user, kind="insurance", name="UL", currency="CAD",
                                        start_date=date(2020, 1, 1), payment=Decimal("100"), rate=Decimal("2"),
                                        term_years=20, current_value=Decimal("4000"),
                                        current_value_date=date(2026, 1, 1), yearly_cost=Decimal("360"))
        s = summarize(pol, today=date(2026, 1, 15))
        self.assertEqual(s["expected_rates"], ["0", "2", "4"])
        self.assertEqual([p["date"] for p in s["expected"]], ["2027-01-01", "2031-01-01", "2036-01-01", "2040-01-01"])
        self.assertEqual(s["expected"][0]["values"][0], "4840.00")      # 0%: + 12 × (100 − 30)
        low, mid, high = (Decimal(v) for v in s["expected"][-1]["values"])
        self.assertTrue(low < mid < high)
        self.assertEqual(s["monthly_split"], {"premium": "100.00", "cost": "30.00", "invested": "70.00"})


class FixedDepositTests(TestCase):
    def setUp(self):
        self.user = make_user("fd@example.test")

    def test_cumulative_fd(self):
        fd = Investment.objects.create(user=self.user, kind="fd", name="FD", currency="INR",
                                       start_date=date(2026, 1, 1), payment=Decimal("100000"),
                                       rate=Decimal("7"), months=12)
        s = summarize(fd, today=date(2026, 7, 2))
        self.assertEqual(s["maturity"], "107185.90")               # 1,00,000 × 1.0175⁴
        self.assertEqual(s["maturity_date"], "2027-01-01")
        self.assertGreater(Decimal(s["value_now"]), Decimal("103000"))
        self.assertLess(Decimal(s["value_now"]), Decimal("104000"))
        self.assertEqual(summarize(fd, today=date(2027, 2, 1))["worth"], "107185.90")

    def test_payout_fd(self):
        fd = Investment.objects.create(user=self.user, kind="fd", name="FD", currency="INR",
                                       start_date=date(2026, 1, 1), payment=Decimal("100000"),
                                       rate=Decimal("7"), months=12, interest_payout="quarterly")
        s = summarize(fd, today=date(2026, 7, 15))
        self.assertEqual(s["interest_per_payout"], "1750.00")
        self.assertEqual(s["payouts_received"], 2)
        self.assertEqual(s["interest_received"], "3500.00")
        self.assertEqual(s["interest"], "7000.00")
        self.assertEqual(s["worth"], "100000.00")                  # the interest went to your account

    def test_api_needs_amount_and_tenure(self):
        client = APIClient()
        client.force_authenticate(self.user)
        res = client.post("/api/fp/investments/", {"kind": "fd", "name": "FD", "currency": "INR",
                                                   "start_date": "2026-01-01", "months": 12}, format="json")
        self.assertEqual(res.status_code, 400)
        res = client.post("/api/fp/investments/", {"kind": "fd", "name": "FD", "currency": "INR", "rate": "7",
                                                   "start_date": "2026-01-01", "months": 12, "payment": "50000"},
                          format="json")
        self.assertEqual(res.status_code, 201, res.data)


class InsuranceValidationTests(TestCase):
    def test_unlikely_years_and_costs_are_refused(self):
        client = APIClient()
        client.force_authenticate(make_user("val@example.test"))
        base = {"kind": "insurance", "name": "UL", "currency": "CAD", "start_date": "2026-10-28", "payment": "100"}
        post = lambda **kw: client.post("/api/fp/investments/", {**base, **kw}, format="json").status_code
        self.assertEqual(post(paying_years=1272), 400)
        self.assertEqual(post(paying_years=30, term_years=20), 400)
        self.assertEqual(post(yearly_cost="5000"), 400)
        self.assertEqual(post(yearly_cost="700", term_years=40), 201)


class SavingsOverviewTests(TestCase):
    def test_contributions_and_long_term_goals(self):
        from .investments import savings_overview
        from .models import EmergencyFund
        user = make_user("sav@example.test")
        EmergencyFund.objects.create(user=user, target_amount=Decimal("3000"), current_balance=Decimal("500"),
                                     monthly_contribution=Decimal("100"))
        Investment.objects.create(user=user, kind="insurance", name="UL Policy", provider="Insurer", currency="CAD",
                                  start_date=date(2020, 3, 1), payment=Decimal("300"), payment_frequency="quarterly",
                                  rate=Decimal("0"), paying_years=10, term_years=20)
        Investment.objects.create(user=user, kind="rd", name="RD", currency="INR", start_date=date(2026, 1, 5),
                                  payment=Decimal("7000"), payment_frequency="monthly", rate=Decimal("7"), months=24)
        Investment.objects.create(user=user, kind="rd", name="Old RD", currency="INR", start_date=date(2020, 1, 5),
                                  payment=Decimal("1000"), payment_frequency="monthly", rate=Decimal("7"), months=12)
        o = savings_overview(user, today=date(2026, 12, 5))
        per = {c["name"]: (c["currency"], c["per_month"]) for c in o["contributions"]}
        self.assertEqual(per, {"Emergency fund": ("CAD", "100.00"), "UL Policy": ("CAD", "100.00"),
                               "RD": ("INR", "7000.00")})                       # the matured RD is left out
        self.assertEqual(len(o["long_term"]), 1)
        goal = o["long_term"][0]
        self.assertEqual((goal["name"], goal["premiums_end"], goal["maturity_date"]), ("UL Policy", "2030-03-01", "2040-03-01"))
        self.assertAlmostEqual(goal["paid_progress"], 70.0)                     # 28 of 40 quarterly premiums
        res = APIClient()
        res.force_authenticate(user)
        self.assertEqual(res.get("/api/fp/savings-overview/").status_code, 200)

    def test_only_the_invested_part_of_a_premium_counts_and_chits_show_profit(self):
        from .investments import savings_overview
        user = make_user("sav2@example.test")
        RecurringItem.objects.create(user=user, label="Pay", amount=Decimal("2000"), category="income",
                                     frequency="biweekly", due_day=1)
        Investment.objects.create(user=user, kind="insurance", name="UL", currency="CAD", start_date=date(2022, 1, 1),
                                  payment=Decimal("200"), payment_frequency="monthly", rate=Decimal("5"),
                                  paying_years=20, term_years=40, yearly_cost=Decimal("600"))
        chit = Investment.objects.create(user=user, kind="chit", name="Chit", currency="INR", start_date=date(2026, 1, 10),
                                         payment=Decimal("5000"), months=20, chit_value=Decimal("100000"),
                                         prized=True, prized_date=date(2026, 3, 10), prize_amount=Decimal("80000"),
                                         deposit_where="chit_company", deposit_amount=Decimal("80000"),
                                         deposit_rate=Decimal("7.3"), deposit_start=date(2026, 3, 10))
        for month in (1, 2, 3):
            InvestmentPayment.objects.create(investment=chit, date=date(2026, month, 10), amount=Decimal("4500"))
        o = savings_overview(user, today=date(2026, 4, 9))
        ul = next(c for c in o["contributions"] if c["name"] == "UL")
        self.assertEqual((ul["per_month"], ul["premium_per_month"], ul["cost_per_month"]), ("150.00", "200.00", "50.00"))
        c = o["savings"][0]
        self.assertEqual((c["paid_so_far"], c["prized"], c["deposit_interest_so_far"]), ("13500.00", True, "480.00"))
        self.assertIsNotNone(c["profit_at_end"])
        total_in = Decimal(c["paid_so_far"]) + Decimal(c["still_to_pay"])
        self.assertEqual(c["profit_pct"], str((Decimal(c["profit_at_end"]) / total_in * 100).quantize(Decimal("0.1"))))
        self.assertEqual(o["income_per_month"], "4333.33")                   # biweekly 2,000 × 26 / 12

    def test_worth_now_and_ahead_leaves_debts_out(self):
        from expenses.models import Account, Statement
        from .investments import savings_worth
        from .models import Debt
        user = make_user("worth@example.test")
        chq = Account.objects.create(user=user, name="Chq", kind="chequing")
        Statement.objects.create(user=user, account=chq, filename="c.pdf", period_start=date(2026, 11, 1),
                                 period_end=date(2026, 11, 30), new_balance=Decimal("1200.00"))
        over = Account.objects.create(user=user, name="Over", kind="savings")
        Statement.objects.create(user=user, account=over, filename="o.pdf", period_start=date(2026, 11, 1),
                                 period_end=date(2026, 11, 30), new_balance=Decimal("-50.00"))
        Debt.objects.create(user=user, name="Card", current_balance=Decimal("900"), minimum_payment=Decimal("25"),
                            annual_interest_rate=Decimal("20"), debt_type="credit_card")
        Investment.objects.create(user=user, kind="rd", name="RD", currency="INR", start_date=date(2026, 1, 5),
                                  payment=Decimal("1000"), rate=Decimal("7"), months=24)
        chit = Investment.objects.create(user=user, kind="chit", name="Chit", currency="INR", start_date=date(2026, 1, 10),
                                         payment=Decimal("5000"), months=20, chit_value=Decimal("100000"),
                                         prized=True, prized_date=date(2026, 3, 10), prize_amount=Decimal("80000"),
                                         deposit_where="chit_company", deposit_amount=Decimal("80000"),
                                         deposit_rate=Decimal("7.3"), deposit_start=date(2026, 3, 10))
        InvestmentPayment.objects.create(investment=chit, date=date(2026, 1, 10), amount=Decimal("4500"))
        Investment.objects.create(user=user, kind="fd", name="FD", currency="INR", start_date=date(2026, 1, 1),
                                  payment=Decimal("50000"), rate=Decimal("6"), months=36, interest_payout="quarterly")
        w = savings_worth(user, today=date(2026, 12, 5))
        self.assertEqual(w["years"], [1, 5, 10, 20])
        by = {i["name"]: i for i in w["items"]}
        self.assertNotIn("Bank accounts", by)                                         # bank balances and debts: out
        rd = by["RD"]
        self.assertGreater(Decimal(rd["at"]["1"]), Decimal(rd["now"]))
        # Matured in Jan 2028, then reinvested at its own 7%.
        self.assertAlmostEqual(float(rd["at"]["20"]) / float(rd["at"]["5"]), 1.07 ** ((date(2046, 12, 5) - date(2031, 12, 5)).days / 365), places=4)
        self.assertEqual(rd["return_pct"], "7.0")
        c = by["Chit"]
        self.assertIsNotNone(c["return_pct"])
        # Paid out by the end: the deposit with all its interest.
        interest_end = Decimal("80000") * Decimal("0.073") * Decimal((date(2027, 8, 10) - date(2026, 3, 10)).days) / 365
        paid_out = Decimal("80000") + interest_end
        # ...then that payout reinvested at the deposit's 7.3% from Aug 10, 2027.
        again = paid_out * Decimal("1.073") ** (Decimal((date(2027, 12, 5) - date(2027, 8, 10)).days) / 365)
        self.assertEqual(Decimal(c["at"]["1"]), again.quantize(Decimal("0.01")))
        self.assertIn("deposit auto-renewed at 7.3%", c["note"])
        # Keep saving: a new chit after this one adds to it; the RD renewed with the same deposit too.
        self.assertGreater(Decimal(c["at_saving"]["20"]), Decimal(c["at"]["20"]))
        self.assertGreater(Decimal(c["at_saving"]["1"]), Decimal(c["at"]["1"]))                 # ended Aug 2027, new one by Dec
        self.assertGreater(Decimal(rd["at_saving"]["20"]), Decimal(rd["at"]["20"]))
        # An FD that pays its interest out: the interest goes back in.
        fd = by["FD"]
        self.assertAlmostEqual(float(fd["at"]["20"]), 50000 * 1.06 ** ((date(2046, 12, 5) - date(2026, 12, 5)).days / 365), places=0)
        self.assertIn("interest reinvested", fd["note"])
        self.assertIsNone(fd["at_saving"])


class InvestmentPlannerPaymentTests(TestCase):
    """Adding an RD, chit or insurance makes its Planner payment; edits follow; closing stops it."""

    def setUp(self):
        from unittest import mock
        from django.contrib.auth import get_user_model
        from rest_framework.test import APIClient
        from .fx import save_rates
        self.user = get_user_model().objects.create_user(email="ip@example.test", username="ip", password="x-Test-12345")
        self.api = APIClient()
        self.api.force_authenticate(self.user)
        save_rates({"INR": 62.5}, self.user)
        p = mock.patch("financial_planner.fx._fetch")
        p.start()
        self.addCleanup(p.stop)

    def add(self, **kw):
        data = {"kind": "rd", "name": "Home RD", "currency": "INR", "start_date": "2026-03-16", "payment": "6250",
                "rate": "7", "months": 12, **kw}
        res = self.api.post("/api/fp/investments/", data, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        return Investment.objects.get(pk=res.data["id"])

    def test_rd_gets_a_monthly_planner_payment_in_its_own_currency(self):
        inv = self.add()
        rec = inv.recurring_item
        self.assertEqual((rec.label, rec.amount, rec.original_amount, rec.original_currency, rec.due_day, rec.frequency),
                         ("Home RD", Decimal("100.00"), Decimal("6250.00"), "INR", 16, "monthly"))

    def test_none_and_fd_get_no_planner_payment(self):
        self.assertIsNone(self.add(planner_payment="none").recurring_item)
        self.assertIsNone(self.add(kind="fd", name="Home FD").recurring_item)

    def test_yearly_premium_only_in_its_month_and_edits_follow(self):
        from .services import _desired_items
        inv = self.add(kind="insurance", name="Policy", payment="12500", payment_frequency="yearly", start_date="2025-06-05",
                       paying_years=10)
        keys = lambda y, m: [k for k, _ in _desired_items(self.user, y, m)[0] if k[:2] == ("recurring", inv.recurring_item_id)]
        self.assertEqual((keys(2026, 6), keys(2026, 7)), ([("recurring", inv.recurring_item_id)], []))
        self.api.patch(f"/api/fp/investments/{inv.id}/", {"payment": "25000"}, format="json")
        inv.recurring_item.refresh_from_db()
        self.assertEqual(inv.recurring_item.amount, Decimal("400.00"))
        self.api.patch(f"/api/fp/investments/{inv.id}/", {"is_active": False}, format="json")
        inv.recurring_item.refresh_from_db()
        self.assertFalse(inv.recurring_item.is_active)


class InvestmentAccountTests(TestCase):
    """An investment account (e.g. a TFSA at a robo-advisor): open-ended deposits,
    the balance from the app, and the contribution room the deposits use up."""

    def setUp(self):
        self.user = make_user("acct@example.test")
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def test_tfsa_deposits_value_and_room(self):
        res = self.client.post("/api/fp/investments/", {
            "kind": "portfolio", "name": "Test TFSA", "provider": "Robo", "currency": "CAD",
            "start_date": "2026-01-02", "payment": "60", "payment_frequency": "biweekly", "rate": "4",
            "account_type": "tfsa", "contribution_room": "5000", "room_as_of": "2026-01-01",
            "recurring_item": None, "planner_payment": "none"}, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        inv = Investment.objects.get(pk=res.data["id"])
        s = summarize(inv, date(2026, 3, 1))
        # Deposits every 2 weeks from Jan 2: Jan 2, 16, 30, Feb 13, 27 = 5.
        self.assertEqual(s["payments_made"], 5)
        self.assertEqual(Decimal(s["paid_so_far"]), Decimal("300.00"))
        self.assertGreater(Decimal(s["value_now"]), Decimal("300"))            # a little growth at 4%
        self.assertEqual(Decimal(s["room_used"]), Decimal("300.00"))
        self.assertEqual(Decimal(s["room_left"]), Decimal("4700.00"))
        self.assertFalse(s["over_room"])
        self.assertEqual(Decimal(s["deposits_a_year"]).quantize(Decimal("1")), Decimal("1564"))

        # The balance from the app replaces the estimate.
        inv.current_value, inv.current_value_date = Decimal("310"), date(2026, 3, 1)
        inv.save()
        self.assertEqual(Decimal(summarize(inv, date(2026, 3, 1))["value_now"]).quantize(Decimal("1")), Decimal("310"))

        # It counts toward net worth.
        worth = self.client.get("/api/fp/net-worth/").data
        self.assertIn("Test TFSA", [i["name"] for i in worth["investments"]])

    def test_no_end_date_and_no_room_for_non_registered(self):
        bad = self.client.post("/api/fp/investments/", {
            "kind": "portfolio", "name": "X", "currency": "CAD", "start_date": "2026-01-02",
            "payment": "60", "payment_frequency": "biweekly", "months": 12}, format="json")
        self.assertEqual(bad.status_code, 400)
        inv = Investment.objects.create(user=self.user, kind="portfolio", name="Cash", currency="CAD",
                                        start_date=date(2026, 1, 2), payment=Decimal("50"),
                                        payment_frequency="monthly", account_type="non_registered",
                                        contribution_room=Decimal("1000"))
        self.assertNotIn("room_left", summarize(inv, date(2026, 6, 1)))
