"""Aurora as a personal assistant: the whole picture, what she notices on her own,
and the notes she keeps about the user (with their kind)."""
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from expenses.models import Account, Statement, StatementTransaction
from financial_planner.models import Investment, RecurringItem, SavingsGoal

from .models import Memory
from .noticing import noticed
from .personal import memory_lines, remember
from .picture import get_whole_picture
from .tools import MUTATING_TOOLS, TOOL_HANDLERS, TOOL_SCHEMAS


class Base(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(email="pic@example.test", username="pic", password="x-Test-12345")
        self.other = User.objects.create_user(email="pic2@example.test", username="pic2", password="x-Test-12345")
        self.chq = Account.objects.create(user=self.user, name="Bank Chequing", kind="chequing", institution="Bank")
        self.card = Account.objects.create(user=self.user, name="Test Visa", kind="credit_card", institution="Bank")
        self.api = APIClient()
        self.api.force_authenticate(self.user)

    def statement(self, account, start, end, **summary):
        return Statement.objects.create(user=account.user, account=account, filename="s.pdf",
                                        period_start=start, period_end=end, **summary)

    def tx(self, st, d, title, amount, category="", kind="skipped"):
        return StatementTransaction.objects.create(user=st.user, statement=st, account=st.account, date=d, title=title,
                                                   description=title.upper(), amount=Decimal(amount), kind=kind,
                                                   category=category)

    def months_of_spending(self, takeout_in_sept="-90.00", clothes="0"):
        """June to September: pay, rent and groceries from the bank; takeout (and clothes) on the card."""
        bank = self.statement(self.chq, date(2026, 6, 1), date(2026, 9, 30))
        card = self.statement(self.card, date(2026, 6, 1), date(2026, 9, 30))
        for m in (6, 7, 8, 9):
            self.tx(bank, date(2026, m, 1), "Payroll Deposit", "3000.00", kind="income")
            self.tx(bank, date(2026, m, 2), "Rent", "-1200.00", "Housing", kind="expense")
            self.tx(bank, date(2026, m, 6), "Grocer", "-300.00", "Food & Dining", kind="expense")
            self.tx(card, date(2026, m, 10), "Pizza Place", takeout_in_sept if m == 9 else "-90.00",
                    "Drinks & Bars", kind="card")
            self.tx(bank, date(2026, m, 27), "Phone Co", "-60.00", "Bills & Utilities", kind="expense")
            if clothes != "0":
                self.tx(card, date(2026, m, 12), "Clothes Store", f"-{clothes}", "Clothing & Shopping", kind="card")


class WholePictureTests(Base):
    def test_everything_together_savings_protected(self):
        self.months_of_spending()
        RecurringItem.objects.create(user=self.user, label="Pay", amount=Decimal("1500"), category="income",
                                     frequency="biweekly", anchor_date=date(2026, 1, 2))
        RecurringItem.objects.create(user=self.user, label="Phone", amount=Decimal("60"), due_day=5)
        rd = RecurringItem.objects.create(user=self.user, label="RD deposit", amount=Decimal("100"), due_day=12,
                                          category="transfer")
        Investment.objects.create(user=self.user, kind="rd", name="Test RD", currency="CAD", start_date=date(2026, 1, 12),
                                  payment=Decimal("100"), rate=Decimal("7"), months=24, recurring_item=rd)
        SavingsGoal.objects.create(user=self.user, name="Trip", target=Decimal("1000"), saved=Decimal("200"))
        remember(self.user, "Wants to visit family in March", kind="goal")
        pic = get_whole_picture(self.user)
        self.assertTrue(pic["ok"])
        for part in ("spending", "planner", "cards", "bank", "savings", "about_the_user", "noticed"):
            self.assertIn(part, pic)
            self.assertNotEqual(pic[part], {"ok": False, "message": "Couldn't load this part."}, part)
        planner = pic["planner"]
        self.assertEqual([r["label"] for r in planner["savings_protected"]], ["RD deposit"])
        self.assertEqual([r["label"] for r in planner["bills"]], ["Phone"])
        self.assertEqual(planner["income"][0]["per_month"], "3250.00")          # biweekly, per month
        self.assertEqual(pic["spending"]["months"][0]["month"], "2026-09")
        cats = {c["category"]: c["average"] for c in pic["spending"]["average_per_month_by_category"]}
        self.assertEqual(cats["Drinks & Bars"], "90.00")         # card purchases count under their own category
        self.assertNotIn("Credit card payment", cats)
        self.assertEqual(pic["savings"]["goals"][0]["name"], "Trip")
        self.assertIn("Goal: Wants to visit family in March", pic["about_the_user"])

    def test_aurora_can_call_it(self):
        self.assertIs(TOOL_HANDLERS["get_whole_picture"], get_whole_picture)
        self.assertIn("get_whole_picture", {t["name"] for t in TOOL_SCHEMAS})
        self.assertNotIn("get_whole_picture", MUTATING_TOOLS)

    def test_no_statements_yet(self):
        pic = get_whole_picture(self.user)
        self.assertIn("note", pic["spending"])
        self.assertEqual(pic["noticed"], [])


class NoticingTests(Base):
    def test_above_usual_and_nothing_for_yourself(self):
        self.months_of_spending(takeout_in_sept="-260.00")
        notes = noticed(self.user, today=date(2026, 10, 5))
        up = [n for n in notes if n["type"] == "above_usual"]
        self.assertEqual(len(up), 1)
        self.assertEqual((up[0]["category"], up[0]["spent"], up[0]["usual"]), ("Drinks & Bars", "260.00", "90.00"))
        self.assertIn("September 2026", up[0]["detail"])
        self.assertTrue(any(n["type"] == "nothing_for_you" for n in notes))

    def test_money_for_yourself_stops_the_nudge(self):
        self.months_of_spending(clothes="60.00")
        self.assertFalse(any(n["type"] == "nothing_for_you" for n in noticed(self.user, today=date(2026, 10, 5))))
        StatementTransaction.objects.filter(title="Clothes Store").delete()
        self.assertTrue(any(n["type"] == "nothing_for_you" for n in noticed(self.user, today=date(2026, 10, 5))))
        RecurringItem.objects.create(user=self.user, label="Personal money", amount=Decimal("100"), due_day=1)
        self.assertFalse(any(n["type"] == "nothing_for_you" for n in noticed(self.user, today=date(2026, 10, 5))))

    def test_good_news_and_goals(self):
        self.months_of_spending()
        self.statement(self.card, date(2026, 8, 1), date(2026, 8, 31), new_balance=Decimal("2000"))
        self.statement(self.card, date(2026, 9, 1), date(2026, 9, 30), new_balance=Decimal("1700"))
        today = date(2026, 10, 5)
        SavingsGoal.objects.create(user=self.user, name="Trip", target=Decimal("1000"), saved=Decimal("400"),
                                   target_date=today + timedelta(days=70))
        SavingsGoal.objects.create(user=self.user, name="Far off", target=Decimal("1000"), saved=Decimal("0"),
                                   target_date=today + timedelta(days=300))
        notes = noticed(self.user, today=today)
        down = next(n for n in notes if n["type"] == "cards_down")
        self.assertEqual((down["severity"], down["down_by"]), ("good", "300.00"))
        goals = [n for n in notes if n["type"] == "goal_soon"]
        self.assertEqual([g["goal"] for g in goals], ["Trip"])
        self.assertEqual(goals[0]["weeks_left"], 10)
        self.assertEqual(notes[-1]["severity"], "good")                   # warnings first, good news last

    def test_shown_when_the_chat_opens_and_in_the_brief(self):
        self.months_of_spending(takeout_in_sept="-260.00")
        r = self.api.get("/api/assistant/alerts/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("alerts", r.data)
        self.assertTrue(any(n["type"] == "above_usual" for n in r.data["noticed"]))
        self.assertIn("noticed", TOOL_HANDLERS["get_daily_brief"](self.user))


@mock.patch("financial_planner.access.DEFAULT_PAGES", ["aurora"])   # these test users have Aurora switched on
class KnowsYouTests(Base):
    def test_kinds_reach_the_prompt(self):
        remember(self.user, "Payday is every second Friday")
        remember(self.user, "Keep savings untouched", kind="decision")
        remember(self.user, "Money stress keeps them up at night", kind="worry")
        remember(self.user, "odd", kind="nonsense")                          # unknown kind -> fact
        self.assertEqual(Memory.objects.get(text="odd").kind, "fact")
        self.assertEqual(memory_lines(self.user)[:3], ["Payday is every second Friday",
                                                       "Decision: Keep savings untouched",
                                                       "Worry: Money stress keeps them up at night"])
        self.assertEqual(remember(self.user, "keep savings untouched", kind="preference")["message"], "Already noted.")
        self.assertEqual(Memory.objects.get(text="Keep savings untouched").kind, "preference")
        answer = NS(stop_reason="end_turn", content=[NS(type="text", text="Hi!")])
        with mock.patch("assistant.views.anthropic.Anthropic") as A, \
             mock.patch("assistant.views.settings.ANTHROPIC_API_KEY", "k"):
            A.return_value.messages.create.return_value = answer
            self.api.post("/api/assistant/chat/", {"messages": [{"role": "user", "content": "hi"}], "force_ai": True},
                          format="json")
            system = "".join(b["text"] for b in A.return_value.messages.create.call_args.kwargs["system"])
        self.assertIn("Preference: Keep savings untouched", system)
        self.assertIn("Savings are protected", system)
        self.assertIn("get_whole_picture", system)

    def test_room_for_100(self):
        for i in range(100):
            Memory.objects.create(user=self.user, text=f"note {i}")
        self.assertFalse(remember(self.user, "one more")["ok"])

    def test_the_list_and_removing(self):
        remember(self.user, "Wants a new laptop", kind="goal")
        remember(self.user, "Likes short answers", kind="preference")
        Memory.objects.create(user=self.other, text="Someone else's note")
        r = self.api.get("/api/assistant/memories/")
        self.assertEqual([n["text"] for n in r.data["notes"]], ["Wants a new laptop", "Likes short answers"])
        self.assertEqual(r.data["notes"][0]["kind_label"], "Goal")
        self.assertEqual(r.data["max"], 100)
        theirs = Memory.objects.get(user=self.other).id
        self.assertEqual(self.api.delete("/api/assistant/memories/", {"id": theirs}, format="json").status_code, 404)
        r = self.api.delete("/api/assistant/memories/", {"id": r.data["notes"][0]["id"]}, format="json")
        self.assertEqual([n["text"] for n in r.data["notes"]], ["Likes short answers"])
        r = self.api.delete("/api/assistant/memories/", {"all": True}, format="json")
        self.assertEqual(r.data["notes"], [])
        self.assertTrue(Memory.objects.filter(user=self.other).exists())
