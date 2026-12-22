from datetime import date
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from expenses.models import Expense
from financial_planner.models import Debt, RecurringItem, SavingsGoal
from .quick import answer


@mock.patch("financial_planner.access.DEFAULT_PAGES", ["aurora"])   # these test users have Aurora switched on
class QuickAnswerTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="qa@example.test", username="qa", password="x-Test-12345")
        self.today = date(2026, 3, 10)
        Debt.objects.create(user=self.user, name="Card", current_balance=Decimal("1000"), credit_limit=Decimal("2000"),
                            annual_interest_rate=Decimal("24"), minimum_payment=Decimal("40"), due_day=12)
        RecurringItem.objects.create(user=self.user, label="Pay", amount=Decimal("3000"), due_day=1, category="income")
        RecurringItem.objects.create(user=self.user, label="Rent", amount=Decimal("1500"), due_day=1, category="fixed_expense")
        Expense.objects.create(user=self.user, title="Lunch", amount=Decimal("25"), category="Food & Dining", date=self.today)
        SavingsGoal.objects.create(user=self.user, name="Trip", target=Decimal("1000"), saved=Decimal("250"))

    def ask(self, q):
        return answer(self.user, q, today=self.today)

    def test_common_questions(self):
        self.assertEqual(self.ask("When am I debt free?")["intent"], "debt_free")
        self.assertIn("debt-free by", self.ask("when will i be debt-free")["reply"])
        self.assertIn("Card minimum payment: $40.00", self.ask("What's due this week?")["reply"])
        self.assertIn("$25.00", self.ask("How much did I spend this month?")["reply"])
        self.assertIn("Trip: $250.00 of $1,000.00 (25%)", self.ask("how are my goals")["reply"])
        self.assertIn("$20.00 a month in interest", self.ask("how much interest am i paying")["reply"])
        self.assertIn("50%", self.ask("what's my credit utilization")["reply"])
        self.assertEqual(self.ask("which card should I pay first?")["intent"], "extra")
        self.assertEqual(self.ask("What's my net worth")["intent"], "net_worth")
        self.assertEqual(self.ask("how much can I still spend this month")["intent"], "left_to_spend")

    def test_due_in_n_days(self):
        r = self.ask("What are the payments due in next 10 days?")
        self.assertTrue(r["reply"].startswith("Due in the next 10 days"), r["reply"])
        self.assertIn("next 14 days", self.ask("whats due in the next 2 weeks")["reply"])

    def test_planned_recurring_total(self):
        RecurringItem.objects.create(user=self.user, label="Savings", amount=Decimal("120"), category="transfer",
                                     frequency="biweekly")
        r = self.ask("How much is my planned recurring payments and list all")
        self.assertEqual(r["intent"], "recurring")
        # 1,500 rent + 120 every 2 weeks (= 260 a month)
        self.assertIn("$1,760.00 a month (2 items)", r["reply"])
        self.assertIn("Plus $40.00 a month in debt minimums", r["reply"])
        self.assertIn("Planned income: $3,000.00", r["reply"])
        self.assertIn("leaves $1,200.00 a month", r["reply"])

    def test_other_questions_go_to_the_ai(self):
        self.assertIsNone(self.ask("Write me a poem about glaciers"))
        self.assertIsNone(self.ask("x " * 100))

    @override_settings(ANTHROPIC_API_KEY="")
    @mock.patch("assistant.quick.timezone.localdate", return_value=date(2026, 3, 10))   # the card is due on the 12th
    def test_chat_answers_without_the_ai(self, _today):
        client = APIClient()
        client.force_authenticate(self.user)
        res = client.post("/api/assistant/chat/", {"messages": [{"role": "user", "content": "what's due this week"}]}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.data["quick"])
        self.assertIn("Card minimum payment", res.data["reply"])
        res = client.post("/api/assistant/chat/", {"messages": [{"role": "user", "content": "tell me a joke"}]}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertIn("I can't reach my AI right now", res.data["reply"])
        self.assertIn("When am I debt-free?", res.data["reply"])


class ChatLoggingTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="log@example.test", username="log", password="x-Test-12345")
        self.today = date(2026, 3, 10)
        self.visa = Debt.objects.create(user=self.user, name="RBC Visa 7K", current_balance=Decimal("1000"),
                                        annual_interest_rate=Decimal("20"), minimum_payment=Decimal("40"))
        Debt.objects.create(user=self.user, name="RBC Mastercard", current_balance=Decimal("500"),
                            annual_interest_rate=Decimal("20"), minimum_payment=Decimal("20"))
        Expense.objects.create(user=self.user, title="Smoke", amount=Decimal("19"), category="Smoke & Vape", date=self.today)

    def ask(self, q):
        return answer(self.user, q, today=self.today)

    def latest(self):
        return Expense.objects.filter(user=self.user).order_by("-id").first()

    def test_logs_expenses(self):
        r = self.ask("spent $20 on gas today")
        self.assertEqual(r["intent"], "log_expense")
        self.assertEqual(r["actions"][0]["tool"], "add_expense")
        e = self.latest()
        self.assertEqual((e.title, e.amount, e.category, e.date), ("Gas", Decimal("20"), "Transport", self.today))
        self.ask("coffee 4.50 yesterday")
        e = self.latest()
        self.assertEqual((e.title, e.amount, e.category, e.date), ("Coffee", Decimal("4.50"), "Food & Dining", date(2026, 3, 9)))
        self.ask("smoke 16.41")                        # same category as last time
        self.assertEqual(self.latest().category, "Smoke & Vape")
        self.ask("bought lunch for $1,015.50")
        self.assertEqual(self.latest().amount, Decimal("1015.50"))
        self.ask("$15 for laundry")
        self.assertEqual(self.latest().title, "Laundry")
        self.ask("paid 12 for parking")                # no card called that: an expense
        self.assertEqual(self.latest().title, "Parking")

    def test_undo(self):
        self.ask("spent 30 on a haircut")
        self.assertEqual(self.latest().title, "Haircut")
        self.assertEqual(self.ask("undo")["intent"], "undo")
        self.assertFalse(Expense.objects.filter(title="Haircut").exists())
        self.assertIn("nothing", self.ask("undo")["reply"])
        self.assertTrue(Expense.objects.filter(title="Smoke").exists())   # never touches other entries

    def test_card_payments(self):
        r = self.ask("paid $300 on rbc 7k")
        self.assertEqual(r["intent"], "log_payment")
        self.visa.refresh_from_db()
        self.assertEqual(self.visa.current_balance, Decimal("700"))
        self.assertIn("$1,000.00 → $700.00", r["reply"])
        self.assertIn("Which one", self.ask("paid 50 on rbc")["reply"])         # two RBC cards
        self.assertIn("Did you pay", self.ask("rbc 7k 100")["reply"])          # asks, doesn't guess
        self.visa.refresh_from_db()
        self.assertEqual(self.visa.current_balance, Decimal("700"))

    def test_questions_are_not_logged(self):
        before = Expense.objects.count()
        for q in ("how much did I spend on gas", "what's due this week", "When am I debt-free?", "is 20 on gas a lot"):
            self.assertNotEqual((self.ask(q) or {}).get("intent"), "log_expense", q)
        self.assertEqual(Expense.objects.count(), before)


@mock.patch("financial_planner.access.DEFAULT_PAGES", ["aurora"])   # these test users have Aurora switched on
class LearnedQuestionTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="lq@example.test", username="lq", password="x-Test-12345")
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def ask(self, text):
        return self.client.post("/api/assistant/chat/", {"messages": [{"role": "user", "content": text}]}, format="json")

    @override_settings(ANTHROPIC_API_KEY="")
    def test_questions_asked_twice_become_quick_questions(self):
        self.ask("What are my planned recurring payments?")
        self.assertEqual(self.client.get("/api/assistant/quick-questions/").data["yours"], [])   # once isn't enough
        self.ask("what are my planned recurring payments")                    # same question, typed differently
        self.ask("Tell me a story about money")                               # goes to the AI: counted, not instant
        self.ask("tell me a story about money!")
        self.ask("spent $20 on gas")                                          # a record, not a question
        self.ask("spent $20 on gas")
        d = self.client.get("/api/assistant/quick-questions/").data
        self.assertEqual([(q["text"], q["count"], q["instant"]) for q in d["yours"]],
                         [("tell me a story about money!", 2, False), ("what are my planned recurring payments", 2, True)]
                         if d["yours"][0]["text"].startswith("tell") else
                         [("what are my planned recurring payments", 2, True), ("tell me a story about money!", 2, False)])
        self.assertIn("When am I debt-free?", d["common"])

    @override_settings(ANTHROPIC_API_KEY="")
    def test_hide_and_per_user(self):
        for _ in range(2):
            self.ask("How are my savings goals?")
        r = self.client.delete("/api/assistant/quick-questions/", {"text": "how are my savings goals"}, format="json")
        self.assertEqual(r.data["yours"], [])
        other = get_user_model().objects.create_user(email="lq2@example.test", username="lq2", password="x-Test-12345")
        c = APIClient()
        c.force_authenticate(other)
        self.assertEqual(c.get("/api/assistant/quick-questions/").data["yours"], [])


class TooSpecificTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="ts@example.test", username="ts", password="x-Test-12345")
        Debt.objects.create(user=self.user, name="CIBC Visa", current_balance=Decimal("1000"), annual_interest_rate=Decimal("20"),
                            minimum_payment=Decimal("30"))
        Debt.objects.create(user=self.user, name="Education loan", current_balance=Decimal("5000"), annual_interest_rate=Decimal("8"),
                            minimum_payment=Decimal("100"))
        SavingsGoal.objects.create(user=self.user, name="Trip to Kerala", target=Decimal("2000"))

    def ask(self, q):
        return answer(self.user, q, today=date(2026, 11, 28))

    def test_specific_questions_go_to_the_ai(self):
        for q in ("How much interest did CIBC charge this year?", "what's due on my cibc statement",
                  "what's my education loan minimum", "how is the kerala goal going",
                  "how much did I spend in 2025", "why is my interest so high", "what if I pay 500 more",
                  "compare my spending to last year", "how long until I'm debt free with $300 extra"):
            self.assertIsNone(self.ask(q), q)

    def test_general_questions_stay_instant(self):
        for q, intent in (("How much interest am I paying?", "interest"), ("What's due this week?", "due"),
                          ("When am I debt-free?", "debt_free"), ("Which card should get the extra?", "extra"),
                          ("How are my savings goals?", "goals"), ("How much did I spend last month?", "spending")):
            r = self.ask(q)
            self.assertIsNotNone(r, q)
            self.assertEqual(r["intent"], intent, q)


@mock.patch("financial_planner.access.DEFAULT_PAGES", ["aurora"])   # these test users have Aurora switched on
class AskProperlyTests(TestCase):
    def test_force_ai_skips_the_quick_answer(self):
        from types import SimpleNamespace as NS
        user = get_user_model().objects.create_user(email="fa@example.test", username="fa", password="x-Test-12345")
        c = APIClient()
        c.force_authenticate(user)
        q = {"messages": [{"role": "user", "content": "How much interest am I paying?"}]}
        self.assertTrue(c.post("/api/assistant/chat/", q, format="json").data["quick"])      # quick by default
        answer_ = NS(stop_reason="end_turn", content=[NS(type="text", text="Here's the full picture.")])
        with mock.patch("assistant.views.anthropic.Anthropic") as A, mock.patch("assistant.views.settings.ANTHROPIC_API_KEY", "k"):
            A.return_value.messages.create.return_value = answer_
            r = c.post("/api/assistant/chat/", {**q, "force_ai": True}, format="json")
        self.assertEqual(r.data["reply"], "Here's the full picture.")
        self.assertNotIn("quick", r.data)


class NewQuickAnswerTests(TestCase):
    """What you owe, the biggest expense, this month vs last, the emergency fund date,
    what's free to invest, and the card plan's extra."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(email="nq@example.test", username="nq", password="x-Test-12345")
        self.today = date(2026, 3, 10)                                   # a Tuesday
        Debt.objects.create(user=self.user, name="Card", debt_type="credit_card", current_balance=Decimal("1000"),
                            credit_limit=Decimal("2000"), annual_interest_rate=Decimal("24"), minimum_payment=Decimal("40"), due_day=12)
        Debt.objects.create(user=self.user, name="Loan", debt_type="loan", current_balance=Decimal("3000"),
                            annual_interest_rate=Decimal("8"), minimum_payment=Decimal("100"), due_day=20)
        RecurringItem.objects.create(user=self.user, label="Pay", amount=Decimal("3000"), due_day=1, category="income")
        RecurringItem.objects.create(user=self.user, label="Rent", amount=Decimal("1500"), due_day=1, category="fixed_expense")
        for title, amount, day in (("Groceries", "80", 9), ("Shoes", "120", 10), ("Coffee", "5", 9), ("Old TV", "900", 2)):
            Expense.objects.create(user=self.user, title=title, amount=Decimal(amount), category="Other",
                                   date=date(2026, 3, day))

    def ask(self, q):
        return answer(self.user, q, today=self.today)

    def test_owed(self):
        r = self.ask("How much do I owe?")
        self.assertEqual(r["intent"], "owed")
        self.assertIn("You owe $4,000.00 across 2 debts ($1,000.00 on cards)", r["reply"])
        self.assertTrue(r["reply"].index("Loan") < r["reply"].index("Card"))          # biggest first

    def test_biggest_expense_this_week(self):
        r = self.ask("what's my biggest expense this week")
        self.assertEqual(r["intent"], "biggest")
        self.assertIn("Shoes: $120.00", r["reply"])                 # the TV on Mar 2 was last week
        self.assertIn("Old TV: $900.00", self.ask("biggest expense this month")["reply"])

    def test_this_month_vs_last_month(self):
        Expense.objects.create(user=self.user, title="Feb thing", amount=Decimal("400"), category="Other",
                               date=date(2026, 2, 5))
        Expense.objects.create(user=self.user, title="Late Feb", amount=Decimal("600"), category="Other",
                               date=date(2026, 2, 20))
        r = self.ask("how is this month vs last month?")
        self.assertEqual(r["intent"], "compare_months")
        self.assertIn("$1,105.00", r["reply"])                     # this month so far
        self.assertIn("$1,000.00 in all", r["reply"])              # February
        self.assertIn("about $400.00", r["reply"])                  # Feb 1-10
        self.assertIn("ahead of that pace", r["reply"])

    def test_emergency_fund_date_and_invest_room(self):
        from financial_planner.models import EmergencyFund, Investment
        EmergencyFund.objects.create(user=self.user, target_amount=Decimal("1000"))
        Investment.objects.create(user=self.user, kind="rd", name="Saver", currency="CAD", start_date=date(2026, 3, 6),
                                  payment=Decimal("100"), payment_frequency="biweekly", rate=Decimal("0"),
                                  in_emergency_fund=True)
        r = self.ask("When is my emergency fund full?")
        self.assertEqual(r["intent"], "emergency_fund")
        # $100 now; 9 more every 2 weeks from Mar 20: the 9th is Jul 10.
        self.assertIn("$100.00 of $1,000.00 (10%), full around Jul 10, 2026", r["reply"])
        self.assertIn("Made up of Saver", r["reply"])
        self.assertIn("Emergency fund:", self.ask("how are my savings goals")["reply"])
        r = self.ask("how much can I afford to invest?")
        self.assertEqual(r["intent"], "invest_room")
        self.assertIn("not investment advice", r["reply"])

    def test_extra_follows_the_card_plan(self):
        from financial_planner.usage_plan import set_strategy
        set_strategy(self.user, "usage")
        r = self.ask("Which card should get the extra?")
        self.assertEqual(r["intent"], "extra")
        self.assertIn("card plan", r["reply"])
        self.assertNotIn("Highest rate first", r["reply"])


class ChatDatesAndUndoTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="cd@example.test", username="cd", password="x-Test-12345")
        self.today = date(2026, 3, 10)                                   # a Tuesday
        self.visa = Debt.objects.create(user=self.user, name="RBC Visa 7K", current_balance=Decimal("1000"),
                                        annual_interest_rate=Decimal("20"), minimum_payment=Decimal("40"))

    def ask(self, q):
        return answer(self.user, q, today=self.today)

    def day_of(self, q):
        self.ask(q)
        return Expense.objects.filter(user=self.user).order_by("-id").first().date

    def test_more_dates(self):
        self.assertEqual(self.day_of("coffee 4.50 on monday"), date(2026, 3, 9))
        self.assertEqual(self.day_of("spent 20 on gas last friday"), date(2026, 3, 6))
        self.assertEqual(self.day_of("lunch 12 on tuesday"), date(2026, 3, 3))        # today is Tuesday: last week's
        self.assertEqual(self.day_of("spent 30 on groceries on mar 2"), date(2026, 3, 2))
        self.assertEqual(self.day_of("bought shoes for $60 on dec 20"), date(2025, 12, 20))   # not in the future
        self.assertEqual(self.day_of("$15 for laundry 3 days ago"), date(2026, 3, 7))
        self.assertEqual(self.day_of("parking 8 on the 1st"), date(2026, 3, 1))
        self.assertEqual(self.day_of("snack 3 on the 25th"), date(2026, 2, 25))
        self.assertEqual(self.day_of("tea 2 on 4th of march"), date(2026, 3, 4))

    def test_undo_a_card_payment(self):
        from financial_planner.services import get_or_create_month_plan
        get_or_create_month_plan(self.user, 2026, 3)
        r = self.ask("paid $300 on rbc 7k")
        self.assertIn('Say "undo"', r["reply"])
        self.visa.refresh_from_db()
        self.assertEqual(self.visa.current_balance, Decimal("700"))
        r = self.ask("undo")
        self.assertEqual(r["intent"], "undo")
        self.assertIn("Took back the $300.00 payment on RBC Visa 7K", r["reply"])
        self.visa.refresh_from_db()
        self.assertEqual(self.visa.current_balance, Decimal("1000"))
        self.assertIn("nothing", self.ask("undo")["reply"])                 # not twice

    def test_undo_a_payoff_reopens_the_debt(self):
        self.ask("paid $1,000 on rbc 7k")
        self.visa.refresh_from_db()
        self.assertFalse(self.visa.is_active)
        self.ask("undo")
        self.visa.refresh_from_db()
        self.assertTrue(self.visa.is_active)
        self.assertEqual(self.visa.current_balance, Decimal("1000"))

    def test_undo_takes_the_latest_of_expense_and_payment(self):
        self.ask("paid $100 on rbc 7k")
        self.ask("coffee 4")
        self.ask("undo")                                        # the coffee
        self.assertFalse(Expense.objects.filter(user=self.user, title="Coffee").exists())
        self.visa.refresh_from_db()
        self.assertEqual(self.visa.current_balance, Decimal("900"))
        self.ask("undo")                                        # then the payment
        self.visa.refresh_from_db()
        self.assertEqual(self.visa.current_balance, Decimal("1000"))


class ChartTests(TestCase):
    """Charts come from the app's own figures, in chart requests and with quick answers."""

    def setUp(self):
        from financial_planner.models import EmergencyFund, Investment
        self.user = get_user_model().objects.create_user(email="ch@example.test", username="ch", password="x-Test-12345")
        self.today = date(2026, 3, 10)
        Debt.objects.create(user=self.user, name="Card", current_balance=Decimal("1000"), credit_limit=Decimal("2000"),
                            annual_interest_rate=Decimal("24"), minimum_payment=Decimal("100"), due_day=12)
        Debt.objects.create(user=self.user, name="Loan", debt_type="loan", current_balance=Decimal("500"),
                            annual_interest_rate=Decimal("8"), minimum_payment=Decimal("50"), due_day=20)
        RecurringItem.objects.create(user=self.user, label="Pay", amount=Decimal("3000"), due_day=1, category="income")
        RecurringItem.objects.create(user=self.user, label="Rent", amount=Decimal("1500"), due_day=1, category="fixed_expense")
        for title, amount, d, cat in (("Groceries", "80", date(2026, 3, 9), "Household"),
                                      ("Dinner", "40", date(2026, 3, 8), "Food & Dining"),
                                      ("Feb shop", "300", date(2026, 2, 5), "Household")):
            Expense.objects.create(user=self.user, title=title, amount=Decimal(amount), category=cat, date=d)
        EmergencyFund.objects.create(user=self.user, target_amount=Decimal("500"))
        Investment.objects.create(user=self.user, kind="rd", name="Saver", currency="CAD", start_date=date(2026, 3, 6),
                                  payment=Decimal("100"), payment_frequency="biweekly", rate=Decimal("0"),
                                  in_emergency_fund=True)

    def ask(self, q):
        return answer(self.user, q, today=self.today)

    def test_every_kind_builds_from_the_apps_figures(self):
        from .charts import KINDS, build_chart
        for kind in KINDS:
            c = build_chart(self.user, kind, today=self.today)
            if kind in ("net_worth", "category_by_month", "matching_by_month", "debt_plan"):
                continue                                  # needs months of history / a category or name
            self.assertIsNotNone(c, kind)
            self.assertTrue(c["data"], kind)
            self.assertIn(c["type"], ("bar", "hbar", "line"), kind)
        cats = build_chart(self.user, "spending_by_category", today=self.today)
        self.assertEqual(cats["data"][0], {"label": "Household", "spent": 80.0})
        owed = build_chart(self.user, "debts", today=self.today)["data"]
        self.assertEqual([r["label"] for r in owed], ["Card", "Loan"])
        fund = build_chart(self.user, "emergency_fund", today=self.today)
        self.assertEqual(fund["data"][-1]["balance"], 500.0)      # reaches the target
        self.assertIsNone(build_chart(self.user, "nonsense", today=self.today))

    def test_one_category_and_a_name_by_month(self):
        from expenses.models import Account, Statement, StatementTransaction
        from .charts import build_chart
        c = build_chart(self.user, "category_by_month", today=self.today, category="household")
        self.assertEqual([(r["label"], r["spent"]) for r in c["data"]], [("Feb 26", 300.0), ("Mar 26", 80.0)])
        self.assertEqual(c["headline"]["value"], 380.0)
        self.assertIsNone(build_chart(self.user, "category_by_month", today=self.today))
        bank = Account.objects.create(user=self.user, name="Chequing", kind="chequing")
        st = Statement.objects.create(user=self.user, account=bank, filename="s.pdf",
                                      period_start=date(2026, 1, 1), period_end=date(2026, 3, 31))
        for d, amt in ((date(2026, 1, 15), "-200"), (date(2026, 3, 2), "-150"), (date(2026, 3, 3), "50")):
            StatementTransaction.objects.create(user=self.user, statement=st, account=bank, date=d, title="Sendmoney Co",
                                                description="SENDMONEY CO TRANSFER", amount=Decimal(amt), kind="transfer")
        m = build_chart(self.user, "matching_by_month", today=self.today, text="sendmoney")
        self.assertEqual([(r["label"], r["spent"]) for r in m["data"]], [("Jan 26", 200.0), ("Feb 26", 0.0), ("Mar 26", 150.0)])
        self.assertIsNone(build_chart(self.user, "matching_by_month", today=self.today, text="zz"))

    def test_debt_free_gives_the_planner_and_a_realistic_date(self):
        from .charts import build_chart
        reply = self.ask("When am I debt-free?")["reply"]
        self.assertIn("By your Planner, you're debt-free by", reply)
        self.assertIn("Realistically:", reply)
        c = build_chart(self.user, "debt_payoff", today=self.today)
        self.assertEqual([x["key"] for x in c["series"]], ["owed", "realistic"])
        self.assertTrue(c["headline"]["sub"].startswith("Realistic:"))
        self.assertEqual(c["data"][-1]["owed"], 0.0)

    def test_debt_plan_minimum_vs_extra_from_a_month(self):
        from .charts import build_chart
        c = build_chart(self.user, "debt_plan", today=self.today, debt="loan", start="2026-05", extra=100)
        self.assertEqual(c["plan"]["debt"], "Loan")
        self.assertEqual(c["plan"]["extra_from"], "May 2026")
        rows = {r["label"]: r for r in c["data"]}
        self.assertEqual(rows["Apr 26"]["minimum"], rows["Apr 26"]["with_extra"])      # extra not started yet
        self.assertLess(rows["May 26"]["with_extra"], rows["May 26"]["minimum"])
        self.assertEqual(c["plan"]["paid_off_with_extra"], "Jul 2026")
        self.assertEqual(c["plan"]["paid_off_minimum_only"], "Jan 2027")
        self.assertGreater(c["plan"]["interest_saved"], 0)
        self.assertEqual(c["headline"]["text"], "Jul 2026")
        self.assertIsNone(build_chart(self.user, "debt_plan", today=self.today, debt="nothing"))

    def test_cards_under_90_next_month(self):
        from unittest import mock
        from .charts import build_chart
        Debt.objects.filter(user=self.user, name="Card").update(current_balance=Decimal("1980"))     # 99% of 2000
        RecurringItem.objects.filter(user=self.user, label="Pay").update(amount=Decimal("1650"))   # little left over
        with mock.patch("django.utils.timezone.localdate", return_value=self.today):
            c = build_chart(self.user, "cards_under_90", today=self.today)
        row = c["data"][0]
        self.assertEqual(row["label"], "Card")
        self.assertGreaterEqual(row["planner"], 90)
        self.assertLess(row["with_extra"], 90)
        self.assertGreater(row["extra"], 0)
        self.assertEqual(c["ref"]["value"], 90)
        self.assertTrue(c["headline"]["text"].startswith("$"))

    def test_chart_requests_and_charts_with_answers(self):
        r = self.ask("chart my spending by month")
        self.assertEqual(r["intent"], "chart")
        self.assertEqual(r["charts"][0]["kind"], "spending_by_month")
        self.assertEqual(self.ask("graph my card usage")["charts"][0]["kind"], "card_usage")
        self.assertEqual(self.ask("show me a chart of my debt payoff")["charts"][0]["kind"], "debt_payoff")
        self.assertEqual(self.ask("chart my spending by category last month")["charts"][0]["data"][0]["label"], "Household")
        self.assertIn("I can draw these", self.ask("draw me a chart")["reply"])
        self.assertEqual(self.ask("How much do I owe?")["charts"][0]["kind"], "debts")
        self.assertEqual(self.ask("When is my emergency fund full?")["charts"][0]["kind"], "emergency_fund")
        self.assertNotIn("charts", self.ask("how much did I spend on coffee this month") or {})

    def test_the_show_chart_tool(self):
        from .tools import show_chart
        r = show_chart(self.user, "debts")
        self.assertTrue(r["ok"])
        self.assertEqual(r["chart"]["kind"], "debts")
        self.assertFalse(show_chart(self.user, "pie_of_dreams")["ok"])
