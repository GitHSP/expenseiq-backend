"""The Suggestions page: shares of the income, targets, what to do next, and Aurora's summary."""
from datetime import date, datetime, timedelta, timezone as tz
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import override_settings
from rest_framework.test import APIClient

from financial_planner.access import PageAccess
from financial_planner.models import ChecklistItem, Debt, Investment, MonthlyPlan, RecurringItem

from . import suggestions as S
from .models import SuggestionMark, SuggestionPrefs
from .test_picture import Base

TODAY = date(2026, 10, 12)
URL = "/api/assistant/suggestions/"


class SuggestionsTests(Base):
    def setUp(self):
        super().setUp()
        for u in (self.user, self.other):
            PageAccess.objects.create(user=u, pages=["dashboard", "aurora"])
        now = mock.patch("financial_planner.day_views.local_now", return_value=datetime(2026, 10, 12, 9, tzinfo=tz.utc))
        now.start()
        self.addCleanup(now.stop)

    def plan(self, month=10, ticked=False):
        """Pay 3000; rent 1200 and phone 60, a card 500, savings 300, an INR deposit 100, INR to family 90."""
        if month == 10:
            RecurringItem.objects.create(user=self.user, label="Pay", amount=Decimal("3000"), category="income",
                                         frequency="monthly", due_day=20)
        self.debt = Debt.objects.filter(user=self.user).first() or Debt.objects.create(
            user=self.user, name="Test Visa", debt_type="credit_card", current_balance=Decimal("2000"),
            credit_limit=Decimal("4000"), minimum_payment=Decimal("60"), annual_interest_rate=Decimal("20"), due_day=25)
        rd = RecurringItem.objects.create(user=self.user, label=f"Deposit {month}", amount=Decimal("100"), due_day=28,
                                          original_amount=Decimal("6500"), original_currency="INR")
        Investment.objects.create(user=self.user, name="RD", kind="rd", currency="INR", recurring_item=rd,
                                  start_date=date(2026, 1, 1))
        plan = MonthlyPlan.objects.create(user=self.user, year=2026, month=month)
        rows = [("Rent", 1200, "fixed_expense", {}), ("Phone", 60, "auto_debit", {}),
                ("Visa", 500, "debt_min", {"linked_debt": self.debt}), ("Emergency fund", 300, "savings", {}),
                ("Deposit", 100, "fixed_expense", {"recurring_item": rd, "original_currency": "INR"}),
                ("Family", 90, "transfer", {"original_currency": "INR"})]
        for label, amount, cat, extra in rows:
            ChecklistItem.objects.create(monthly_plan=plan, label=label, amount=Decimal(amount), category=cat, due_day=28,
                                         is_completed=ticked, **extra)
        return plan

    def get(self):
        res = self.api.get(URL)
        self.assertEqual(res.status_code, 200)
        return res.data

    def group(self, data, key):
        return next(g for g in data["where"]["groups"] if g["key"] == key)

    # ── where the income goes ──

    def test_everything_adds_up_to_the_income(self):
        self.months_of_spending()
        self.plan()
        w = self.get()["where"]
        amounts = {g["key"]: Decimal(g["amount"]) for g in w["groups"]}
        # Rent and phone are in the Planner; the 300 of groceries isn't, so the usual adds it.
        self.assertEqual(w["everyday"], "300.00")
        self.assertEqual(amounts, {"bills": 1560, "debt": 500, "savings": 400, "india": 90, "you": 0})
        self.assertEqual(sum(amounts.values()) + Decimal(w["left"]["amount"]), Decimal(w["income"]))
        self.assertEqual(sum(g["percent"] for g in w["groups"]) + w["left"]["percent"], 100)
        self.assertEqual(self.group({"where": w}, "bills")["usual_percent"], 52)

    def test_a_deposit_in_rupees_is_savings_and_family_is_india(self):
        self.plan()
        d = self.get()
        self.assertEqual(self.group(d, "savings")["amount"], "400.00")
        self.assertEqual(self.group(d, "india")["amount"], "90.00")

    def test_the_usual_comes_from_ticked_payments_not_the_card_payment_twice(self):
        self.months_of_spending()
        self.plan()
        self.plan(month=9, ticked=True)
        self.assertEqual(self.group(self.get(), "savings")["usual_percent"], 13)        # 400 of 3000

    def test_a_bill_paid_by_card_is_not_counted_on_top(self):
        plan = self.plan()
        rec = RecurringItem.objects.create(user=self.user, label="Streaming", amount=Decimal("20"), paid_by_card=True)
        ChecklistItem.objects.create(monthly_plan=plan, label="Streaming", amount=Decimal("20"), category="fixed_expense",
                                     recurring_item=rec)
        w = self.get()["where"]
        self.assertEqual(self.group({"where": w}, "bills")["amount"], "1260.00")
        self.assertEqual(w["on_cards"], "20.00")

    def test_more_going_out_than_coming_in(self):
        plan = self.plan()
        ChecklistItem.objects.create(monthly_plan=plan, label="Big bill", amount=Decimal("2000"), category="fixed_expense", due_day=28)
        d = self.get()
        self.assertEqual(d["where"]["left"]["amount"], "-1250.00")
        self.assertIn("CA$1,250 more than your income", d["summary"]["text"])
        self.assertFalse([s for s in d["suggestions"] if s["key"].startswith("spare")])
        self.assertEqual(d["suggestions"][0]["title"], "Find CA$1,250 to balance this month")

    def test_no_income_yet(self):
        d = self.get()
        self.assertIsNone(d["where"]["left"])
        self.assertIn("Add your pay", d["summary"]["text"])

    # ── expected, then updated by the statements ──

    def test_this_month_is_expected_and_says_so(self):
        self.months_of_spending()
        self.plan()
        d = self.get()
        self.assertFalse(d["where"]["final"])
        self.assertIn("updated once your statement is in", d["summary"]["text"])
        self.assertEqual(d["months"], ["2026-10", "2026-09", "2026-08", "2026-07", "2026-06"])

    def test_a_past_month_shows_what_the_statements_say_next_to_what_was_expected(self):
        self.months_of_spending()
        self.plan()
        self.plan(month=9, ticked=True)
        st = self.chq.statements.first()
        self.tx(st, date(2026, 9, 15), "Visa payment", "-650.00", "Credit card payment", kind="expense")
        self.tx(st, date(2026, 9, 16), "Money transfer", "-250.00", "Abroad Expense", kind="expense")
        d = self.api.get(URL, {"month": "2026-09"}).data
        w = d["where"]
        self.assertTrue(w["final"])
        self.assertEqual({g["key"]: g["amount"] for g in w["groups"]},
                         {"bills": "1560.00", "debt": "650.00", "savings": "400.00", "india": "150.00", "you": "0.00"})
        self.assertEqual(self.group(d, "debt")["expected"], "500.00")
        self.assertEqual(w["left"]["amount"], "240.00")
        self.assertIn("From your statements", d["summary"]["text"])
        self.assertEqual(d["suggestions"], [])

    def test_a_past_month_without_its_statement_stays_expected(self):
        self.plan()
        self.plan(month=9)
        d = self.api.get(URL, {"month": "2026-09"}).data
        self.assertFalse(d["where"]["final"])
        self.assertEqual(self.group(d, "debt")["amount"], "500.00")
        self.assertIn("still the expected amounts for September 2026", d["summary"]["text"])
        self.assertTrue([s for s in self.get()["suggestions"] if s["key"] == "upload:2026-09"])

    def test_months_there_is_nothing_for(self):
        for m in ("2026-01", "2026-11", "x"):
            self.assertEqual(self.api.get(URL, {"month": m}).status_code, 404)

    def test_a_new_statement_makes_the_summary_old(self):
        self.plan()
        self.write("Fine.")
        self.assertTrue(self.get()["summary"]["by_aurora"])
        st = self.statement(self.chq, date(2026, 9, 1), date(2026, 9, 30))
        type(st).objects.filter(pk=st.pk).update(uploaded_at=datetime(2026, 10, 12, 10, tzinfo=tz.utc))
        self.assertFalse(self.get()["summary"]["by_aurora"])

    def test_aurora_is_told_what_is_expected_and_what_is_final(self):
        self.months_of_spending()
        self.plan()
        facts = S.facts_for_summary(S.build(self.user, TODAY))
        self.assertIn("expected", facts["status"])
        self.assertIn("final", facts["last_month"]["status"])
        self.assertEqual(facts["last_month"]["income"], "CA$3,000")

    # ── what each amount is made of ──

    def adds_up(self, w):
        for g in w["groups"]:
            self.assertEqual(sum(Decimal(p["amount"]) for p in g["parts"]), Decimal(g["amount"]), g["key"])
            for p in g["parts"]:
                if p["rows"]:
                    self.assertEqual(sum(Decimal(r["amount"]) for r in p["rows"]), Decimal(p["amount"]))
        self.assertEqual(sum(Decimal(p["amount"]) for p in w["income_parts"]), Decimal(w["income"]))

    def test_the_parts_add_up_to_every_amount(self):
        self.months_of_spending(clothes="40.00")
        self.plan()
        self.plan(month=9, ticked=True)
        st = self.chq.statements.first()
        self.tx(st, date(2026, 9, 15), "Visa payment", "-650.00", "Credit card payment", kind="expense")
        self.tx(st, date(2026, 9, 16), "Money transfer", "-250.00", "Abroad Expense", kind="expense")
        self.tx(st, date(2026, 9, 17), "Shirt", "-35.50", "Clothing & Shopping", kind="expense")
        now, then = self.get()["where"], self.api.get(URL, {"month": "2026-09"}).data["where"]
        self.adds_up(now)
        self.adds_up(then)
        bills = self.group({"where": then}, "bills")
        rent = next(p for p in bills["parts"] if p["label"] == "Housing")["rows"][0]
        self.assertEqual((rent["date"], rent["title"], rent["amount"], rent["account"]), ("2026-09-02", "Rent", "1200.00", "Bank Chequing"))
        self.assertEqual([m["month"] for m in bills["usual_from"]], ["2026-08", "2026-07", "2026-06"])
        self.assertIn("Loan and savings paid from it", [p["label"] for p in self.group({"where": then}, "india")["parts"]])
        labels = [p["label"] for p in self.group({"where": now}, "bills")["parts"]]
        self.assertEqual(labels, ["Rent", "Phone", "Everyday spending, estimated"])

    def test_refunds_and_premiums_still_add_up(self):
        self.months_of_spending()
        st = self.chq.statements.first()
        self.tx(st, date(2026, 9, 17), "Shirt refund", "35.50", "Clothing & Shopping", kind="expense")
        self.tx(st, date(2026, 9, 18), "Life premium", "-50.00", "Insurance", kind="expense")
        rec = RecurringItem.objects.create(user=self.user, label="Life", amount=Decimal("80"))
        Investment.objects.create(user=self.user, name="Life", kind="insurance", currency="CAD", recurring_item=rec, start_date=date(2026, 1, 1))
        w = self.api.get(URL, {"month": "2026-09"}).data["where"]
        self.adds_up(w)
        self.assertEqual(self.group({"where": w}, "bills")["amount"], "1560.00")

    # ── savings that aren't linked to an investment ──

    def savings_items(self, month, ticked=False):
        plan = MonthlyPlan.objects.get(user=self.user, year=2026, month=month)
        for label, amount, day in (("Test TFSA Investment (16)", 25, 16), ("Broker RD (11)", 100, 11)):
            rec = RecurringItem.objects.create(user=self.user, label=label, amount=Decimal(amount), is_active=False)
            ChecklistItem.objects.create(monthly_plan=plan, label=label, amount=Decimal(amount), category="fixed_expense",
                                         recurring_item=rec, due_day=day, is_completed=ticked)

    def test_a_tfsa_and_an_rd_are_savings_by_name(self):
        self.plan()
        self.savings_items(10)
        d = self.get()
        self.assertEqual(self.group(d, "savings")["amount"], "525.00")
        self.assertEqual(self.group(d, "bills")["amount"], "1260.00")

    def test_what_counts_as_savings_by_name(self):
        for name in ("iA TFSA (Dec 16)", "Wealthsimple RD", "My RRSP", "Mutual fund", "Holiday savings"):
            self.assertTrue(S.SAVING_RE.search(name), name)
        for name in ("Rent 12 King Rd", "Tenant Insurance", "Gym Fee", "Card payment", "Phone"):
            self.assertFalse(S.SAVING_RE.search(name), name)

    def test_savings_on_a_statement_are_not_bills_and_not_counted_twice(self):
        self.months_of_spending()
        self.plan()
        self.plan(month=9, ticked=True)
        self.savings_items(9, ticked=True)
        st = self.chq.statements.first()
        self.tx(st, date(2026, 9, 16), "Some Company", "-25.00", "Insurance", kind="expense")      # the TFSA, by its amount
        self.tx(st, date(2026, 9, 11), "Broker deposit", "-100.00", "Investment", kind="expense")
        self.tx(st, date(2026, 9, 17), "Tenant cover", "-5.00", "Insurance", kind="expense")
        self.tx(st, date(2026, 9, 15), "Lunch", "-25.00", "Food & Dining", kind="expense")         # same amount, not savings
        w = self.api.get(URL, {"month": "2026-09"}).data["where"]
        self.adds_up(w)
        self.assertEqual(self.group({"where": w}, "savings")["amount"], "525.00")
        self.assertEqual(self.group({"where": w}, "bills")["amount"], "1590.00")

    def test_savings_only_on_a_statement_are_shown(self):
        self.months_of_spending()
        st = self.chq.statements.first()
        self.tx(st, date(2026, 9, 11), "Broker deposit", "-100.00", "Investment", kind="expense")
        w = self.api.get(URL, {"month": "2026-09"}).data["where"]
        self.adds_up(w)
        self.assertFalse(w["savings_not_ticked"])
        self.assertEqual(self.group({"where": w}, "savings")["amount"], "100.00")

    def test_tenant_insurance_stays_a_bill_next_to_a_premium_that_saves(self):
        self.months_of_spending()
        plan = self.plan(month=9, ticked=True)
        ChecklistItem.objects.create(monthly_plan=plan, label="Tenant cover", amount=Decimal("4.98"), category="fixed_expense",
                                     due_day=17, is_completed=True)
        rec = RecurringItem.objects.create(user=self.user, label="Life", amount=Decimal("120"))
        Investment.objects.create(user=self.user, name="Life", kind="insurance", currency="CAD", recurring_item=rec, start_date=date(2026, 1, 1))
        st = self.chq.statements.first()
        self.tx(st, date(2026, 9, 17), "Tenant cover", "-4.98", "Insurance", kind="expense")
        self.tx(st, date(2026, 9, 18), "Life premium", "-85.00", "Insurance", kind="expense")
        w = self.api.get(URL, {"month": "2026-09"}).data["where"]
        self.adds_up(w)
        self.assertEqual(self.group({"where": w}, "bills")["amount"], "1564.98")

    # ── the education loan, paid in rupees ──

    def loan_month(self, category="Abroad Expense", plan=True, ticked=True, original="INR", linked=True):
        """September: 600 sent abroad; the loan is 250 of it and the deposit 100."""
        self.months_of_spending()
        p = self.plan(month=9, ticked=True) if plan else None
        loan = Debt.objects.create(user=self.user, name="Study loan", debt_type="loan", current_balance=Decimal("9000"),
                                   minimum_payment=Decimal("250"), annual_interest_rate=Decimal("9"),
                                   original_currency="INR", original_current_balance=Decimal("580000"))
        if plan:
            ChecklistItem.objects.filter(monthly_plan=p, label="Family").delete()
            ChecklistItem.objects.create(monthly_plan=p, label="Study loan", amount=Decimal("250"),
                                         category="debt_min" if linked else "transfer", linked_debt=loan if linked else None,
                                         original_currency=original, due_day=10, is_completed=ticked)
        self.tx(self.chq.statements.first(), date(2026, 9, 9), "Lemfi transfer", "-600.00", category, kind="expense")
        w = self.api.get(URL, {"month": "2026-09"}).data["where"]
        self.adds_up(w)
        return {g["key"]: Decimal(g["amount"]) for g in w["groups"]}, w

    def test_the_loan_is_debt_every_month(self):
        for case in ({}, {"ticked": False}, {"original": ""}, {"linked": False}):
            with self.subTest(case), transaction.atomic():
                got, w = self.loan_month(**case)
                self.assertEqual((got["debt"], got["india"], got["savings"]), (250, 250, 400), case)
                transaction.set_rollback(True)

    def test_a_transfer_filed_as_a_loan_is_counted_once(self):
        got, w = self.loan_month(category="Loan & BNPL Payments")
        self.assertEqual(got["debt"], 600)

    def test_the_loan_in_a_month_without_a_plan_is_estimated(self):
        got, w = self.loan_month(plan=False)
        self.assertEqual((got["debt"], got["india"]), (250, 350))
        self.assertIn("Estimated", self.group({"where": w}, "debt")["parts"][0]["note"])

    # ── targets ──

    def test_savings_never_start_below_what_they_are(self):
        self.assertEqual(S.default_targets({"bills": 50, "debt": 20, "savings": 15}, {"savings": 10, "bills": 48, "debt": 25}),
                         {"bills": 48, "debt": 25, "savings": 15, "you": 5})

    def test_own_targets_saved_checked_and_reset(self):
        self.plan()
        mine = {"bills": 45, "debt": 25, "savings": 15, "you": 5}
        d = self.api.post(URL, {"action": "targets", "targets": mine}, format="json").data
        self.assertTrue(d["where"]["own_targets"])
        self.assertEqual(self.group(d, "bills")["target"], 45)
        for wrong in ({**mine, "bills": 80}, {"bills": 50}, {**mine, "you": -1}, {**mine, "you": "5"}, [1]):
            self.assertEqual(self.api.post(URL, {"action": "targets", "targets": wrong}, format="json").status_code, 400)
        d = self.api.post(URL, {"action": "targets", "targets": None}, format="json").data
        self.assertFalse(d["where"]["own_targets"])

    # ── what to do next ──

    def bank(self, amount):
        self.chq.current_balance, self.chq.balance_updated_at = Decimal(amount), datetime(2026, 10, 12, 8, tzinfo=tz.utc)
        self.chq.save()

    def test_spare_money_goes_to_the_debt_and_never_more_than_is_left(self):
        self.plan()
        self.bank("5000")
        s = next(s for s in self.get()["suggestions"] if s["key"].startswith("spare"))
        self.assertIn("CA$750", s["title"])                      # 3000 - 1260 - 500 - 400 - 90
        self.assertIn("CA$150", s["gain"])                       # 20% of it
        self.assertIn("20%", s["why"])

    def test_an_old_balance_asks_for_a_new_one_and_suggests_no_payment(self):
        self.plan()
        keys = [s["key"] for s in self.get()["suggestions"]]
        self.assertIn("balance", keys)
        self.assertFalse([k for k in keys if k.startswith(("spare", "close", "short"))])

    def test_a_late_payment_comes_first(self):
        plan = self.plan()
        ChecklistItem.objects.create(monthly_plan=plan, label="Water", amount=Decimal("40"), category="fixed_expense", due_day=5)
        self.assertIn("Water", self.get()["suggestions"][0]["title"])

    def test_a_category_above_the_usual(self):
        self.months_of_spending(takeout_in_sept="-200.00")
        self.plan()
        s = next(s for s in self.get()["suggestions"] if s["key"].startswith("above"))
        self.assertIn("CA$110", s["gain"])

    def test_done_and_not_now_hide_it_without_touching_the_planner(self):
        self.plan()
        self.bank("5000")
        before = list(ChecklistItem.objects.values("id", "amount", "is_completed"))
        key = next(s["key"] for s in self.get()["suggestions"] if s["key"].startswith("spare"))
        d = self.api.post(URL, {"action": "mark", "key": key, "state": "done"}, format="json").data
        self.assertNotIn(key, [s["key"] for s in d["suggestions"]])
        self.assertEqual(d["hidden"][0]["key"], key)
        self.assertNotIn(key, [s["key"] for s in self.get()["suggestions"]])
        self.assertEqual(before, list(ChecklistItem.objects.values("id", "amount", "is_completed")))
        SuggestionMark.objects.update(month="2026-09")                                # last month's: it may show again
        self.assertIn(key, [s["key"] for s in self.get()["suggestions"]])
        SuggestionMark.objects.update(month="2026-10")
        self.api.post(URL, {"action": "restore"}, format="json")
        self.assertIn(key, [s["key"] for s in self.get()["suggestions"]])

    def test_wrong_requests(self):
        for body in ({}, {"action": "x"}, {"action": "mark", "key": "nope", "state": "done"}, [1]):
            self.assertEqual(self.api.post(URL, body, format="json").status_code, 400)

    def test_never_suggests_cutting_savings(self):
        self.months_of_spending(takeout_in_sept="-200.00")
        self.plan()
        self.bank("100")
        for s in self.get()["suggestions"]:
            self.assertNotRegex(" ".join(s.values()).lower(), r"emergency fund|cut|pause|deposit")

    # ── the summary ──

    def write(self, text, stop="end_turn", **body):
        with mock.patch("assistant.suggestions.anthropic.Anthropic") as A, \
             mock.patch("assistant.suggestions.settings.ANTHROPIC_API_KEY", "k"), \
             mock.patch("assistant.suggestions.settings.ANTHROPIC_MODEL", "everyday-model"), \
             mock.patch("assistant.suggestion_views.timezone.now", return_value=datetime(2026, 10, 12, 9, tzinfo=tz.utc)):
            create = A.return_value.messages.create
            create.return_value = NS(stop_reason=stop, content=[NS(type="thinking", thinking=""), NS(type="text", text=text)])
            return self.api.post(URL, {"action": "summary", **body}, format="json").data["summary"], create

    def test_written_once_a_day_unless_asked_again(self):
        self.plan()
        s, create = self.write("Your bills take 42% of your income.")
        self.assertTrue(s["by_aurora"])
        self.assertEqual(create.call_args.kwargs["model"], "everyday-model")
        self.assertNotIn(self.user.email, str(create.call_args))
        s, create = self.write("Something new.")
        create.assert_not_called()
        self.assertEqual(self.get()["summary"]["text"], "Your bills take 42% of your income.")
        s, create = self.write("Something new.", again=True)
        self.assertEqual(s["text"], "Something new.")
        SuggestionPrefs.objects.update(summary_at=datetime(2026, 10, 11, 9, tzinfo=tz.utc))
        self.assertFalse(self.get()["summary"]["by_aurora"])                          # yesterday's isn't today's

    def test_a_number_that_isnt_in_the_facts_is_thrown_away(self):
        self.plan()
        for text, stop in (("You could save CA$9,876.", "end_turn"), ("", "refusal"), ("Cut off", "max_tokens")):
            s, _ = self.write(text, stop, again=True)
            self.assertFalse(s["by_aurora"])
            self.assertIn("This month's plan", s["text"])

    def test_a_daily_limit_on_summaries(self):
        self.plan()
        SuggestionPrefs.objects.create(user=self.user, tries_on=TODAY, tries=S.SUMMARIES_A_DAY)
        s, create = self.write("Hello.", again=True)
        create.assert_not_called()
        self.assertTrue(s["limit"])

    # ── who sees what ──

    def test_only_your_own(self):
        self.plan()
        self.bank("5000")
        api = APIClient()
        api.force_authenticate(self.other)
        self.assertEqual(api.get(URL).data["where"]["income"], "0.00")

    @override_settings(AURORA_ADMIN_ONLY=True)
    def test_admin_only_like_aurora(self):
        self.assertEqual(self.api.get(URL).status_code, 403)
        self.assertEqual(self.api.post(URL, {"action": "summary"}, format="json").status_code, 403)
        self.user.is_staff = True
        self.assertEqual(self.api.get(URL).status_code, 200)
        self.assertEqual(APIClient().get(URL).status_code, 401)
