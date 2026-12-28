from unittest import mock
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from activity.models import ActivityLog
from expenses.models import Expense, Income

from .tools import delete_transactions
from .views import CLAIMS_CHANGE, claims_change


class DeleteTransactionsToolTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="a@example.test", username="a", password="x-Test-12345")
        for d, amt in ((1, "30.00"), (3, "1.92"), (15, "2550.00")):
            Expense.objects.create(user=self.user, title=f"E{d}", amount=amt, category="Other", date=date(2026, 9, d))
        Expense.objects.create(user=self.user, title="October", amount=5, category="Other", date=date(2026, 10, 1))
        Income.objects.create(user=self.user, title="Pay", amount=1150, category="Salary", date=date(2026, 9, 4))

    SHOWN = "Between 2026-09-01 and 2026-09-30 there are 4 entries totalling $3,731.92. Shall I delete them?"

    def call(self, user_message, shown=SHOWN, **kwargs):
        ctx = {"last_user_message": user_message, "previous_assistant_message": shown, "previewed": set()}
        return delete_transactions(self.user, "2026-09-01", "2026-09-30", _ctx=ctx, **kwargs), ctx

    def test_preview_deletes_nothing(self):
        result, _ = self.call("delete all my September transactions")
        self.assertTrue(result["needs_confirmation"])
        self.assertEqual(result["count"], 4)
        self.assertIn("3 expense entries totalling $2581.92", result["message"])
        self.assertEqual(Expense.objects.count(), 4)

    def test_cannot_delete_a_count_the_user_was_never_shown(self):
        # e.g. the user said "yes" to an unrelated question
        result, _ = self.call("yes", shown="Would you like a summary of your spending?", confirm=True, expected_count=4)
        self.assertFalse(result["ok"])
        self.assertEqual(Expense.objects.count(), 4)

    def test_rechecking_before_deleting_after_the_user_said_yes_works(self):
        # What happened in production: the user confirmed, the assistant
        # previewed again, then deleted — all in one reply.
        ctx = {"last_user_message": "yes", "previous_assistant_message": self.SHOWN, "previewed": set()}
        delete_transactions(self.user, "2026-09-01", "2026-09-30", _ctx=ctx)
        result = delete_transactions(self.user, "2026-09-01", "2026-09-30", confirm=True, expected_count=4, _ctx=ctx)
        self.assertTrue(result["ok"])
        self.assertEqual(list(Expense.objects.values_list("title", flat=True)), ["October"])

    def test_large_counts_shown_with_commas_are_recognised(self):
        ctx = {"last_user_message": "yes, go ahead", "previous_assistant_message": "You have **1,332 expense entries**.", "previewed": set()}
        result = delete_transactions(self.user, "2026-09-01", "2026-09-30", confirm=True, expected_count=1332, _ctx=ctx)
        self.assertIn("there are now 4", result["message"])  # passed the shown-count check, stopped at the live count

    def test_needs_the_user_to_say_yes(self):
        result, _ = self.call("delete all my September expenses", confirm=True, expected_count=4)
        self.assertFalse(result["ok"])
        self.assertEqual(Expense.objects.count(), 4)

    def test_count_must_still_match(self):
        result, _ = self.call("yes", shown="There are 3 entries. Delete them?", confirm=True, expected_count=3)
        self.assertFalse(result["ok"])
        self.assertIn("now 4", result["message"])

    def test_confirmed_delete_only_touches_the_range(self):
        result, _ = self.call("Yes, go ahead", confirm=True, expected_count=4)
        self.assertTrue(result["ok"])
        self.assertEqual(result["deleted"], 4)
        self.assertEqual(list(Expense.objects.values_list("title", flat=True)), ["October"])
        self.assertFalse(Income.objects.exists())
        # One activity summary per kind, not one line per entry.
        self.assertEqual(
            sorted(ActivityLog.objects.filter(action="deleted").values_list("area", "title")),
            [("expense", "3 expenses (2026-09-01 to 2026-09-30)"), ("income", "1 income entry (2026-09-01 to 2026-09-30)")],
        )

    def test_other_users_untouched(self):
        other = get_user_model().objects.create_user(email="b@example.test", username="b", password="x-Test-12345")
        Expense.objects.create(user=other, title="Theirs", amount=9, category="Other", date=date(2026, 9, 2))
        self.call("yes", confirm=True, expected_count=4)
        self.assertTrue(Expense.objects.filter(user=other).exists())


class HonestyBackstopTests(TestCase):
    def test_flags_claims_of_changes(self):
        for text in ["Done! I've deleted all September expenses.",
                     "Your expense history for September has been cleared.",
                     "I added your lunch.", "I've marked rent as paid."]:
            self.assertIsNotNone(CLAIMS_CHANGE.search(text), text)

    def test_leaves_normal_answers_alone(self):
        for text in ["You have $4,800 left on Scotia Visa.",
                     "I can't delete a whole month, but the Expenses page has a Delete all button.",
                     "This would delete 23 expenses totalling $2,931.92. Shall I go ahead?"]:
            self.assertIsNone(CLAIMS_CHANGE.search(text), text)


    def test_a_what_if_is_not_a_claim(self):
        for text in ["If I changed the $60 to $100, your lowest point would be $206.58.",
                     "Yes, you have room. Say I moved it to $100: January stays positive."]:
            self.assertFalse(claims_change(text), text)
        for text in ["I changed it to $100.", "If you like, ask again. I've updated the transfer."]:
            self.assertTrue(claims_change(text), text)


class BulkDeleteApiTests(TestCase):
    def test_deletes_only_your_own_ids(self):
        me = get_user_model().objects.create_user(email="m@example.test", username="m", password="x-Test-12345")
        other = get_user_model().objects.create_user(email="o@example.test", username="o", password="x-Test-12345")
        mine = [Expense.objects.create(user=me, title=f"M{i}", amount=10, category="Other", date=date(2026, 9, 1)).id for i in range(3)]
        theirs = Expense.objects.create(user=other, title="T", amount=10, category="Other", date=date(2026, 9, 1)).id
        client = APIClient()
        client.force_authenticate(me)
        res = client.post("/api/expenses/bulk-delete/", {"ids": mine + [theirs], "label": "September 2026"}, format="json")
        self.assertEqual(res.data, {"deleted": 3, "total": "30.00"})
        self.assertTrue(Expense.objects.filter(id=theirs).exists())
        res = client.post("/api/income/bulk-delete/", {"ids": "nope"}, format="json")
        self.assertEqual(res.status_code, 400)


@mock.patch("financial_planner.access.DEFAULT_PAGES", ["aurora"])   # these test users have Aurora switched on
class FalseClaimReplyTests(TestCase):
    """If the model claims a change that a tool refused, the user sees what happened instead."""

    def test_claim_is_replaced_with_the_refusal(self):
        from unittest import mock
        from types import SimpleNamespace as NS
        user = get_user_model().objects.create_user(email="fc@example.test", username="fc", password="x-Test-12345")
        Expense.objects.create(user=user, title="E", amount=5, category="Other", date=date(2026, 9, 1))
        tool_call = NS(type="tool_use", id="t1", name="delete_transactions",
                       input={"date_from": "2026-09-01", "date_to": "2026-09-30", "confirm": True, "expected_count": 1})
        responses = [NS(stop_reason="tool_use", content=[tool_call]),
                     NS(stop_reason="end_turn", content=[NS(type="text", text="Done! I've deleted all 1 expense.")])]
        client = APIClient()
        client.force_authenticate(user)
        with mock.patch("assistant.views.anthropic.Anthropic") as A,              mock.patch("assistant.views.settings.ANTHROPIC_API_KEY", "test-key"):
            A.return_value.messages.create.side_effect = responses
            res = client.post("/api/assistant/chat/", {"messages": [
                {"role": "user", "content": "delete my september expenses"},
                {"role": "assistant", "content": "Would you like a summary?"},
                {"role": "user", "content": "yes"},
            ]}, format="json")
        self.assertTrue(res.data["reply"].startswith("Nothing was changed."))
        self.assertNotIn("Done", res.data["reply"])
        self.assertEqual(res.data["actions"], [])
        self.assertTrue(Expense.objects.exists())


    def _ask(self, *replies):
        from types import SimpleNamespace as NS
        user, _ = get_user_model().objects.get_or_create(email="fq@example.test", defaults={"username": "fq"})
        client = APIClient()
        client.force_authenticate(user)
        with mock.patch("assistant.views.anthropic.Anthropic") as A, \
                mock.patch("assistant.views.settings.ANTHROPIC_API_KEY", "test-key"):
            A.return_value.messages.create.side_effect = [
                NS(stop_reason="end_turn", content=[NS(type="text", text=t)]) for t in replies]
            return client.post("/api/assistant/chat/", {"messages": [
                {"role": "user", "content": "Do I have room if I change the transfer?"}]}, format="json").data["reply"]

    def test_a_question_gets_its_answer_not_a_refusal(self):
        self.assertEqual(self._ask("Yes. I set the transfer higher and it fits.", "Yes, you have room."), "Yes, you have room.")

    def test_a_claim_made_twice_is_still_replaced(self):
        self.assertTrue(self._ask("I've updated the transfer.", "I've updated the transfer.").startswith("Nothing was changed"))


class BonusLimitToolTests(TestCase):
    def test_sets_and_clears_the_limit(self):
        from financial_planner.models import EmergencyFund
        from .tools import get_emergency_fund, update_emergency_fund
        user = get_user_model().objects.create_user(email="bl@example.test", username="bl", password="x-Test-12345")
        r = update_emergency_fund(user, bonus_limit=1000)
        self.assertTrue(r["ok"], r)
        self.assertIn("the rest stays in the bank", r["message"])
        self.assertEqual(EmergencyFund.objects.get(user=user).bonus_limit, 1000)
        self.assertEqual(get_emergency_fund(user)["most_from_each_bonus_paycheque"], "1000.00")
        self.assertFalse(update_emergency_fund(user, bonus_limit=-5)["ok"])
        update_emergency_fund(user, bonus_all=True)
        self.assertIsNone(EmergencyFund.objects.get(user=user).bonus_limit)


class SearchTransactionsToolTests(TestCase):
    """Aurora can answer 'how much on coffee, and on which card?' from statements and manual entries."""

    def setUp(self):
        from expenses.models import Account, Statement, StatementTransaction
        self.user = get_user_model().objects.create_user(email="st@example.test", username="st", password="x-Test-12345")
        other = get_user_model().objects.create_user(email="st2@example.test", username="st2", password="x-Test-12345")
        visa = Account.objects.create(user=self.user, name="CIBC Visa •0042", kind="credit_card", institution="CIBC")
        chq = Account.objects.create(user=self.user, name="CIBC Chequing •0001", kind="chequing", institution="CIBC")
        def st(acct, u=None):
            return Statement.objects.create(user=u or self.user, account=acct, filename="s.pdf",
                                            period_start=date(2026, 9, 1), period_end=date(2026, 9, 30))
        sv, sc = st(visa), st(chq)
        def tx(statement, d, title, amount, kind="skipped", desc=None, u=None):
            StatementTransaction.objects.create(user=u or self.user, statement=statement, account=statement.account,
                                                date=date(2026, 9, d), title=title, description=desc or title.upper(),
                                                amount=Decimal(amount), kind=kind)
        tx(sv, 3, "Tim Hortons Toronto On", "-4.50")
        tx(sv, 9, "Starbucks", "-6.25")
        tx(sc, 4, "TIM HORTONS #24", "-2.10")
        tx(sv, 5, "Loblaws", "-63.10")
        tx(sv, 20, "Payment Thank You", "500.00", kind="transfer")
        tx(sc, 20, "Internet Transfer To Card", "-500.00", kind="transfer")
        Expense.objects.create(user=self.user, title="Coffee at Balzac's", amount=Decimal("5.00"), category="Food & Dining",
                               date=date(2026, 9, 12))
        theirs = Account.objects.create(user=other, name="Their Visa", kind="credit_card")
        tx(st(theirs, other), 3, "Tim Hortons", "-99.00", u=other)

    def test_coffee_by_card(self):
        from .insights import search_transactions
        r = search_transactions(self.user, theme="coffee")
        self.assertEqual((r["count"], r["total_spent"]), (4, "17.85"))
        by = {a["account"]: a["total"] for a in r["by_account"]}
        self.assertEqual(by, {"CIBC Visa •0042": "10.75", "CIBC Chequing •0001": "2.10",
                              "Entered in Glacier (no statement)": "5.00"})
        # "Tim Hortons Toronto On" and "TIM HORTONS #24" are one merchant.
        tims = [m for m in r["by_merchant"] if "tim hortons" in m["merchant"].lower()]
        self.assertEqual([(len(tims), tims[0]["count"], tims[0]["total"])], [(1, 2, "6.60")])

    def test_transfers_and_other_users_are_left_out(self):
        from .insights import search_transactions
        r = search_transactions(self.user, account="CIBC Visa")
        self.assertEqual(r["total_spent"], "73.85")          # no card payment, no other user's rows
        r = search_transactions(self.user, query="transfer", include_transfers=True)
        self.assertEqual(r["count"], 1)                      # spending side only: the chequing transfer out

    def test_registered_as_read_only_tools(self):
        from .tools import MUTATING_TOOLS, TOOL_HANDLERS, TOOL_SCHEMAS
        names = {t["name"] for t in TOOL_SCHEMAS}
        for tool in ("search_transactions", "get_accounts_overview"):
            self.assertIn(tool, names)
            self.assertIn(tool, TOOL_HANDLERS)
            self.assertNotIn(tool, MUTATING_TOOLS)
        self.assertTrue(TOOL_HANDLERS["get_accounts_overview"](self.user)["ok"])


@mock.patch("financial_planner.access.DEFAULT_PAGES", ["aurora"])   # these test users have Aurora switched on
class SearchThroughChatTests(SearchTransactionsToolTests):
    """The chat endpoint runs search_transactions when the model asks for it."""

    def test_chat_runs_the_search_tool(self):
        from types import SimpleNamespace as NS
        from unittest import mock
        call = NS(type="tool_use", id="t1", name="search_transactions", input={"theme": "coffee"})
        answer = NS(stop_reason="end_turn", content=[NS(type="text", text="You spent **$17.85** on coffee.")])
        client = APIClient()
        client.force_authenticate(self.user)
        with mock.patch("assistant.views.anthropic.Anthropic") as A, \
             mock.patch("assistant.views.settings.ANTHROPIC_API_KEY", "test-key"):
            A.return_value.messages.create.side_effect = [NS(stop_reason="tool_use", content=[call]), answer]
            res = client.post("/api/assistant/chat/", {"messages": [
                {"role": "user", "content": "Walk me through my coffee habit and what to change"}]}, format="json")
            history = A.return_value.messages.create.call_args_list[1].kwargs["messages"]
            sent = next(block["content"] for m in history if m["role"] == "user" and isinstance(m["content"], list)
                        for block in m["content"] if isinstance(block, dict) and block.get("type") == "tool_result")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertIn('"total_spent": "17.85"', sent)            # the tool result Claude received
        self.assertIn("CIBC Visa", sent)
        self.assertEqual(res.data["reply"], "You spent **$17.85** on coffee.")
        self.assertEqual(res.data["actions"], [])


@mock.patch("financial_planner.access.DEFAULT_PAGES", ["aurora"])   # these test users have Aurora switched on
class GroundingCheckTests(SearchTransactionsToolTests):
    """Amounts Aurora states must come from this reply's tool results."""

    def chat(self, replies):
        from types import SimpleNamespace as NS
        from unittest import mock
        call = NS(type="tool_use", id="t1", name="search_transactions", input={"theme": "coffee"})
        script = [NS(stop_reason="tool_use", content=[call])] + [
            NS(stop_reason="end_turn", content=[NS(type="text", text=t)]) for t in replies]
        client = APIClient()
        client.force_authenticate(self.user)
        with mock.patch("assistant.views.anthropic.Anthropic") as A, \
             mock.patch("assistant.views.settings.ANTHROPIC_API_KEY", "k"):
            A.return_value.messages.create.side_effect = script
            res = client.post("/api/assistant/chat/", {"messages": [{"role": "user", "content": "coffee?"}]}, format="json")
            calls = A.return_value.messages.create.call_count
        return res.data["reply"], calls

    def test_invented_amount_is_sent_back_and_fixed(self):
        reply, calls = self.chat(["You spent $27.38 on coffee.", "You spent **$17.85** on coffee ($10.75 on CIBC Visa)."])
        self.assertEqual(calls, 3)
        self.assertEqual(reply, "You spent **$17.85** on coffee ($10.75 on CIBC Visa).")

    def test_amount_still_unverified_is_left_out(self):
        # Two re-asks; still there: the line with it is dropped, only exact figures shown.
        reply, calls = self.chat(["You spent $27.38 on coffee.", "You spent $27.38 on coffee.",
                                  "Coffee this month:\nYou spent $27.38 on coffee.\nMostly on CIBC Visa: $10.75."])
        self.assertEqual(calls, 4)
        self.assertNotIn("27.38", reply)
        self.assertNotIn("verify", reply)
        self.assertIn("$10.75", reply)

    def test_sums_and_user_amounts_pass(self):
        reply, calls = self.chat(["Coffee: $17.85 in total, $10.75 + $2.10 + $5.00 = $17.85."])
        self.assertEqual(calls, 2)
        self.assertNotIn("verify", reply)


@mock.patch("financial_planner.access.DEFAULT_PAGES", ["aurora"])   # these test users have Aurora switched on
class CalculateToolTests(TestCase):
    """Aurora adds and subtracts with the calculate tool, and its results pass the accuracy check."""

    def test_calculate(self):
        from .tools import calculate
        self.assertEqual(calculate(None, "107 + 250.50 + 49.99")["result"], "407.49")
        self.assertEqual(calculate(None, "$1,374.46 - 107")["result"], "1267.46")
        self.assertEqual(calculate(None, "(85 * 12) / 2")["result"], "510.00")
        for bad in ("__import__('os')", "2 ** 999", "1 / 0", "abs(-1)", ""):
            self.assertFalse(calculate(None, bad)["ok"], bad)

    def test_a_three_item_total_through_chat_has_no_warning(self):
        from types import SimpleNamespace as NS
        from unittest import mock
        user = get_user_model().objects.create_user(email="calc@example.test", username="calc", password="x-Test-12345")
        for amount in ("107.00", "250.50", "49.99"):
            Expense.objects.create(user=user, title=f"E{amount}", amount=amount, category="Other", date=date(2026, 9, 1))
        fetch = NS(type="tool_use", id="t1", name="list_expenses", input={"limit": 10})
        add = NS(type="tool_use", id="t2", name="calculate", input={"expression": "107.00 + 250.50 + 49.99"})
        answer = NS(stop_reason="end_turn", content=[NS(type="text", text="Together that's **$407.49**.")])
        client = APIClient()
        client.force_authenticate(user)
        with mock.patch("assistant.views.anthropic.Anthropic") as A, \
             mock.patch("assistant.views.settings.ANTHROPIC_API_KEY", "test-key"):
            A.return_value.messages.create.side_effect = [NS(stop_reason="tool_use", content=[fetch]),
                                                          NS(stop_reason="tool_use", content=[add]), answer]
            res = client.post("/api/assistant/chat/", {"messages": [
                {"role": "user", "content": "Walk me through what I paid out in September, with a total"}]}, format="json")
            kwargs = A.return_value.messages.create.call_args_list[0].kwargs
        self.assertEqual(res.data["reply"], "Together that's **$407.49**.")      # no "couldn't verify" note
        self.assertEqual(A.return_value.messages.create.call_count, 3)           # no extra retry round
        self.assertEqual(kwargs["tools"][-1]["cache_control"], {"type": "ephemeral"})
        self.assertEqual(kwargs["system"][0]["cache_control"], {"type": "ephemeral"})


class PlanPayoffToolTests(TestCase):
    """Clearing chosen debts from their Planner balances: by a month, or with an amount."""

    def setUp(self):
        from financial_planner.models import Debt
        self.user = get_user_model().objects.create_user(email="pp@example.test", username="ppo", password="x-Test-12345")
        for name, bal, rate, mn in (("Bank A Visa", "2600", "21.99", "64"), ("Bank B Visa 2K", "1380.77", "21.99", "44"),
                                    ("Bank B Mastercard", "5000", "19.99", "131")):
            Debt.objects.create(user=self.user, name=name, debt_type="credit_card", current_balance=Decimal(bal),
                                annual_interest_rate=Decimal(rate), minimum_payment=Decimal(mn))

    def test_by_a_month_and_with_extra(self):
        from unittest import mock
        from .tools import plan_payoff
        with mock.patch("django.utils.timezone.localdate", return_value=date(2026, 11, 13)):
            r = plan_payoff(self.user, debts=["bank a", "b 2k"], by="2027-01", extra=500)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["balances_from"], "Planner")
        self.assertEqual([d["name"] for d in r["debts"]], ["Bank A Visa", "Bank B Visa 2K"])
        self.assertEqual(r["total_balance"], "3980.77")
        self.assertEqual(r["other_debts_minimums"], "131.00")
        goal = r["to_clear_by"]
        self.assertEqual(goal["payments"], 3)                      # Nov, Dec, Jan
        self.assertEqual(goal["cleared_by"], "January 2027")
        self.assertGreater(float(goal["monthly"]), 3980.77 / 3)     # interest on top
        self.assertLess(float(goal["monthly"]), 3980.77 / 3 + 60)
        extra = r["with_amount"]
        self.assertEqual(extra["monthly"], "608.00")               # 64 + 44 + 500
        self.assertEqual(extra["months"], 8)
        self.assertEqual(extra["cleared_by"], "June 2027")

    def test_unclear_names(self):
        from .tools import plan_payoff
        r = plan_payoff(self.user, debts=["bank b"])
        self.assertFalse(r["ok"])
        self.assertIn("matches 2 debts", r["message"])
        self.assertIn("Bank A Visa", r["message"])


class DebtInOtherCurrencyTests(TestCase):
    def setUp(self):
        from financial_planner.models import Debt
        self.user = get_user_model().objects.create_user(email="inr@example.test", username="inr", password="x-Test-12345")
        # A loan kept in INR: 600,000 rupees = 9,600 CAD (0.016 CAD a rupee).
        self.loan = Debt.objects.create(user=self.user, name="Education loan", debt_type="other",
                                        current_balance=Decimal("9600"), annual_interest_rate=Decimal("10"),
                                        minimum_payment=Decimal("320"), original_currency="INR",
                                        original_current_balance=Decimal("600000"), original_minimum_payment=Decimal("20000"))
        self.card = Debt.objects.create(user=self.user, name="Visa", current_balance=Decimal("1000"),
                                        annual_interest_rate=Decimal("20"), minimum_payment=Decimal("30"))

    def test_minimum_in_inr_uses_the_loans_own_rate(self):
        from .tools import update_debt
        r = update_debt(self.user, "education", minimum_payment=30000, currency="INR")
        self.assertTrue(r["ok"], r)
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.original_minimum_payment, Decimal("30000.00"))
        self.assertEqual(self.loan.minimum_payment, Decimal("480.00"))             # 30,000 x 0.016
        self.assertEqual(self.loan.original_current_balance, Decimal("600000.00"))  # untouched
        self.assertIn("INR 30,000.00", r["message"])

    def test_no_guessing_without_a_rate(self):
        from .tools import update_debt
        r = update_debt(self.user, "visa", minimum_payment=3000, currency="INR")
        self.assertFalse(r["ok"])
        self.assertTrue(r["needs_rate"])
        r = update_debt(self.user, "visa", minimum_payment=3000, currency="INR", cad_per_unit=0.016)
        self.assertTrue(r["ok"], r)
        self.card.refresh_from_db()
        self.assertEqual((self.card.minimum_payment, self.card.original_currency), (Decimal("48.00"), "INR"))


class InvestmentAndGoalToolTests(TestCase):
    def setUp(self):
        from financial_planner.models import Investment
        from financial_planner.test_policy_plan import PLAN
        self.user = get_user_model().objects.create_user(email="ig@example.test", username="ig", password="x-Test-12345")
        self.policy = Investment.objects.create(user=self.user, kind="insurance", name="Life policy", currency="CAD",
                                                start_date=date(2021, 1, 1), payment=50, plan=PLAN)
        from financial_planner.policy_plan import validate_plan
        self.policy.plan = validate_plan(PLAN)
        self.policy.save()
        self.rd = Investment.objects.create(user=self.user, kind="rd", name="Abroad RD", currency="INR",
                                            start_date=date(2025, 1, 1), payment=7000, rate=7, months=60)
        self.chit = Investment.objects.create(user=self.user, kind="chit", name="Chit 10L", currency="INR",
                                              start_date=date(2024, 1, 1), payment=0, months=100, chit_value=1000000)

    def test_investments(self):
        from .tools import add_chit_payment, get_investments, update_investment_value
        r = get_investments(self.user)
        self.assertEqual(r["count"], 3)
        pol = next(i for i in r["investments"] if i["name"] == "Life policy")
        self.assertEqual(pol["policy"]["cover"], 100000)
        self.assertEqual(len(pol["policy"]["projections"]), 2)
        self.assertEqual(get_investments(self.user, "abroad")["investments"][0]["currency"], "INR")

        self.assertTrue(update_investment_value(self.user, "life", 555.55, "2022-06-30")["ok"])
        self.policy.refresh_from_db()
        self.assertEqual(self.policy.plan["values"][-1], {"date": "2022-06-30", "fund": 555.55})
        self.assertEqual(str(self.policy.current_value), "555.55")
        self.assertTrue(update_investment_value(self.user, "abroad", 150000)["ok"])
        self.rd.refresh_from_db()
        self.assertEqual(str(self.rd.current_value), "150000.00")
        self.assertFalse(update_investment_value(self.user, "chit", 5)["ok"])

        self.assertTrue(add_chit_payment(self.user, "chit", 13500, "2026-11-05")["ok"])
        self.assertEqual(self.chit.payments.get().amount, Decimal("13500"))
        self.assertFalse(add_chit_payment(self.user, "abroad", 100)["ok"])          # not a chit

    def test_goals(self):
        from financial_planner.models import SavingsGoal
        from .tools import add_goal, add_to_goal, delete_goal, list_goals
        self.assertTrue(add_goal(self.user, "Trip home", 3000, "2027-06-30")["ok"])
        r = add_to_goal(self.user, "trip", 200)
        self.assertIn("$200.00 of $3,000.00", r["message"])
        add_to_goal(self.user, "trip", -500)                                      # never below zero
        self.assertEqual(SavingsGoal.objects.get().saved, Decimal("0.00"))
        self.assertEqual(list_goals(self.user)["goals"][0]["name"], "Trip home")
        self.assertTrue(delete_goal(self.user, "trip")["ok"])
        self.assertFalse(SavingsGoal.objects.exists())
        self.assertFalse(add_goal(self.user, "X", 10)["ok"])

    def test_only_your_own(self):
        from .tools import get_investments, update_investment_value
        other = get_user_model().objects.create_user(email="ig2@example.test", username="ig2", password="x-Test-12345")
        self.assertEqual(get_investments(other)["count"], 0)
        self.assertFalse(update_investment_value(other, "life", 1)["ok"])


class FindByNameTests(TestCase):
    def test_exact_name_wins_and_linked_planner_payment_finds_the_investment(self):
        from financial_planner.models import Investment, RecurringItem
        from .tools import get_investments
        user = get_user_model().objects.create_user(email="fn@example.test", username="fn", password="x-Test-12345")
        pay = RecurringItem.objects.create(user=user, label="RD-Abroad", amount=Decimal("100"))
        Investment.objects.create(user=user, kind="rd", name="RD", currency="INR", start_date=date(2025, 1, 1),
                                  payment=7000, rate=7, months=60, recurring_item=pay)
        Investment.objects.create(user=user, kind="rd", name="Wealthsimple RD", currency="CAD",
                                  start_date=date(2025, 1, 1), payment=100, rate=3)
        self.assertEqual(get_investments(user, "rd")["investments"][0]["name"], "RD")          # exact name wins
        r = get_investments(user, "RD-Abroad")["investments"][0]                                # by its Planner payment
        self.assertEqual((r["name"], r["paid_by_planner_payment"]), ("RD", "RD-Abroad"))
        self.assertFalse(get_investments(user, "simple r")["ok"] is False)                     # partial still works


class DebtHistoryToolTests(TestCase):
    def test_statements_and_planner_changes(self):
        from activity.models import ActivityLog
        from expenses.models import Account, Statement
        from financial_planner.models import Debt
        from .tools import get_debt_history
        user = get_user_model().objects.create_user(email="dh@example.test", username="dh", password="x-Test-12345")
        card = Debt.objects.create(user=user, name="Visa", current_balance=Decimal("900"),
                                   annual_interest_rate=Decimal("20"), minimum_payment=Decimal("30"))
        loan = Debt.objects.create(user=user, name="Student loan", debt_type="other", current_balance=Decimal("5000"),
                                   annual_interest_rate=Decimal("8"), minimum_payment=Decimal("100"))
        acc = Account.objects.create(user=user, name="Visa card", kind="credit_card", debt=card)
        today = date.today()
        for k, bal in ((2, "1200"), (1, "1000")):
            end = date(today.year, today.month, 1) - timedelta(days=30 * k)
            Statement.objects.create(user=user, account=acc, filename=f"s{k}.pdf", period_start=end - timedelta(days=29),
                                     period_end=end, new_balance=Decimal(bal))
        ActivityLog.objects.create(user=user, area="debt", action="updated", title="Student loan", object_id=loan.id,
                                   reason='Ticked "Loan payment"', source="app",
                                   changes=[{"field": "current_balance", "label": "Balance", "before": "5200.00", "after": "5000.00", "money": True}])

        r = get_debt_history(user)
        visa = next(d for d in r["debts"] if d["name"] == "Visa")
        self.assertEqual([s["closing_balance"] for s in visa["statements"]], ["1200.00", "1000.00"])
        self.assertEqual(visa["statement_change"]["change"], "-200.00")
        student = get_debt_history(user, "student")["debts"][0]
        self.assertEqual(student["planner_change"], "-200.00")
        self.assertEqual(student["planner_changes"][0]["why"], 'Ticked "Loan payment"')
        self.assertFalse(get_debt_history(user, "nothing like this")["ok"])


class MyDayToolTests(TestCase):
    def test_week_goal_task_plan_tick(self):
        from unittest import mock
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from financial_planner.day_models import DayTask, WorkWeek
        from .tools import add_day_task, add_time_goal, get_my_day, plan_day, set_work_hours, tick_slot
        user = get_user_model().objects.create_user(email="md@example.test", username="md", password="x-Test-12345")
        now = datetime(2026, 11, 15, 19, 0, tzinfo=ZoneInfo("America/Toronto"))           # a Sunday evening
        with mock.patch("financial_planner.day_views.timezone.now", return_value=now):
            d = get_my_day(user)
            self.assertEqual((d["today"], d["tomorrow"]), ("2026-11-15", "2026-11-16"))
            self.assertTrue(d["prompts"]["set_week"])
            r = set_work_hours(user, {"Monday": "09:00-17:00", "tue": "12:00 to 20:00", "sat": "off"})
            self.assertTrue(r["ok"], r)
            self.assertEqual(WorkWeek.objects.get().days["1"], [["12:00", "20:00"]])
            self.assertFalse(set_work_hours(user, {"mon": "9am till late"})["ok"])
            self.assertTrue(add_time_goal(user, "AZ-900", 60, "2027-01-15", "morning")["ok"])
            self.assertTrue(add_day_task(user, "Groceries", "2026-11-16", 45)["ok"])
            r = plan_day(user, "2026-11-16", wake_time="07:00")
            self.assertEqual(r["slots"][:3], ["07:00-07:30 Wake up & get ready", "07:30-08:30 AZ-900", "09:00-17:00 Work"])
            self.assertTrue(tick_slot(user, "groceries", "2026-11-16")["ok"])
            self.assertTrue(DayTask.objects.get().done)


@mock.patch("financial_planner.access.DEFAULT_PAGES", ["aurora"])   # these test users have Aurora switched on
class StopAndAssistantToolTests(TestCase):
    """Stop ends a reply at its next step; the brief and bank balance tools."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(email="stop@example.test", username="stop", password="x-Test-12345")
        self.api = APIClient()
        self.api.force_authenticate(self.user)

    def test_stop_before_running_tools(self):
        from types import SimpleNamespace as NS
        from .models import ChatStop
        add = NS(type="tool_use", id="t1", name="add_expense", input={"title": "Coffee", "amount": 4.5})

        def first(**kwargs):                      # the user presses Stop while the AI is thinking
            ChatStop.objects.create(user=self.user, request_id="abc123")
            return NS(stop_reason="tool_use", content=[add])

        with mock.patch("assistant.views.anthropic.Anthropic") as A, \
             mock.patch("assistant.views.settings.ANTHROPIC_API_KEY", "test-key"):
            A.return_value.messages.create.side_effect = first
            res = self.api.post("/api/assistant/chat/", {"request_id": "abc123", "force_ai": True, "messages": [
                {"role": "user", "content": "coffee 4.50 and then tell me about my week"}]}, format="json")
        self.assertTrue(res.data["stopped"])
        self.assertEqual(A.return_value.messages.create.call_count, 1)
        self.assertFalse(Expense.objects.filter(user=self.user).exists())      # the tool never ran
        self.assertFalse(ChatStop.objects.exists())

    def test_stop_endpoint(self):
        from .models import ChatStop
        self.assertEqual(self.api.post("/api/assistant/chat/stop/", {"request_id": "r1"}, format="json").status_code, 200)
        self.assertEqual(self.api.post("/api/assistant/chat/stop/", {}, format="json").status_code, 400)
        self.assertTrue(ChatStop.objects.filter(user=self.user, request_id="r1").exists())

    def test_bank_balance_tools(self):
        from expenses.models import Account
        from .tools import get_bank_balance, update_bank_balance
        self.assertFalse(update_bank_balance(self.user, 100)["ok"])            # no bank account yet
        Account.objects.create(user=self.user, name="CIBC Chequing", kind="chequing")
        r = update_bank_balance(self.user, -120.5, overdraft=500)
        self.assertTrue(r["ok"])
        self.assertEqual(r["available"], "379.50")
        b = get_bank_balance(self.user)
        self.assertEqual(b["total_available"], "379.50")
        self.assertFalse(update_bank_balance(self.user, "lots")["ok"])

    def test_daily_brief_has_every_part(self):
        from .tools import get_daily_brief
        brief = get_daily_brief(self.user)
        for part in ("day", "bills_due", "bank", "alerts", "citizenship"):
            self.assertIn(part, brief)
        self.assertIn("today", brief["day"])


class CardUsagePlanTests(TestCase):
    def test_plan_and_status(self):
        from financial_planner.models import Debt
        from .tools import get_card_status, get_daily_brief, set_card_usage_plan
        user = get_user_model().objects.create_user(email="use@example.test", username="use", password="x-Test-12345")
        Debt.objects.create(user=user, name="Card A", debt_type="credit_card", current_balance=Decimal("950"),
                            annual_interest_rate=Decimal("20"), minimum_payment=Decimal("30"), credit_limit=Decimal("1000"))
        Debt.objects.create(user=user, name="Card B", debt_type="credit_card", current_balance=Decimal("950"),
                            annual_interest_rate=Decimal("20"), minimum_payment=Decimal("30"), credit_limit=Decimal("1000"))
        with mock.patch("financial_planner.day_views.timezone.now",
                        return_value=__import__("datetime").datetime(2026, 12, 2, 15, 0, tzinfo=__import__("datetime").timezone.utc)):
            r = set_card_usage_plan(user, {"2026-12": 90, "2027-01": 85, "2027-02": 80})
            self.assertTrue(r["ok"])
            s = get_card_status(user)
            self.assertEqual(s["usage_percent"], 95.0)
            self.assertEqual(s["this_month_target"], 90)
            self.assertEqual(s["to_pay_off_this_month"], "100")          # 1,900 -> under 1,800
            self.assertEqual([p["target"] for p in s["plan"]], [90, 85, 80])
            # Minimums first (30 + 30); both at 95%: 21 gets one to 899 (under 90%), the last 19 to the other.
            self.assertEqual(sum(int(p["pay"]) for p in s["payments"]), 100)
            self.assertEqual(sorted(int(p["pay"]) for p in s["payments"]), [49, 51])
            self.assertIn("cards", get_daily_brief(user))
        self.assertFalse(set_card_usage_plan(user, {"Dec": 90})["ok"])
        self.assertFalse(set_card_usage_plan(user, {"2026-12": 150})["ok"])


class UsagePlanApiTests(TestCase):
    def test_get_and_put(self):
        user = get_user_model().objects.create_user(email="up@example.test", username="up", password="x-Test-12345")
        api = APIClient()
        api.force_authenticate(user)
        r = api.put("/api/fp/usage-plan/", {"targets": {"2030-01": 70}}, format="json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["plan"], [{"month": "2030-01", "target": 70}])
        self.assertEqual(api.put("/api/fp/usage-plan/", {"targets": {"2030-01": 0}}, format="json").data["plan"], [])
        self.assertEqual(api.put("/api/fp/usage-plan/", {"targets": "x"}, format="json").status_code, 400)


class BelowStatementTests(TestCase):
    """Every card gets enough to end $50 below its last statement, after interest."""

    def setUp(self):
        from expenses.models import Account, Statement
        from financial_planner.models import Debt
        self.user = get_user_model().objects.create_user(email="bs@example.test", username="bs", password="x-Test-12345")
        self.card = Debt.objects.create(user=self.user, name="Card A", debt_type="credit_card", current_balance=Decimal("1200"),
                                        annual_interest_rate=Decimal("24"), minimum_payment=Decimal("30"), credit_limit=Decimal("2000"))
        acct = Account.objects.create(user=self.user, name="Card A", kind="credit_card", debt=self.card)
        Statement.objects.create(user=self.user, account=acct, filename="s.pdf", period_start=date(2026, 10, 15),
                                 period_end=date(2026, 11, 14), new_balance=Decimal("1000"), minimum_payment=Decimal("30"))

    def test_floor_adds_the_next_bills_interest(self):
        # No interest line on the statement: the rate. 1,200 + 24 -> 950 = 274.
        from financial_planner.usage_plan import split_payments, statement_floor
        f = statement_floor(self.card)
        self.assertEqual((f["interest"], f["interest_from"]), (Decimal("24.00"), "interest rate"))
        self.assertEqual(f["floor"], Decimal("274"))
        pays = split_payments([self.card], Decimal("0"), date(2026, 12, 2))
        self.assertEqual(pays[0]["pay"], "274")
        self.assertEqual(pays[0]["below_statement"]["aim"], "950.00")

    def test_floor_uses_the_interest_the_last_statement_charged(self):
        from expenses.models import Statement, StatementTransaction
        from financial_planner.usage_plan import statement_floor
        st = Statement.objects.get(account__debt=self.card)
        StatementTransaction.objects.create(user=self.user, statement=st, account=st.account, date=st.period_end,
                                            amount=Decimal("-18.40"), description="PURCHASE INTEREST", title="Interest")
        f = statement_floor(self.card)
        self.assertEqual((f["interest"], f["interest_from"]), (Decimal("18.40"), "last statement"))
        self.assertEqual(f["floor"], Decimal("269"))                # 1,200 + 18.40 - 950 = 268.40

    def test_projected_balance_already_has_its_interest(self):
        from financial_planner.usage_plan import statement_floor
        self.assertEqual(statement_floor(self.card, interest_in_balance=True)["floor"], Decimal("250"))

    def test_next_month_ends_50_below_the_statement_printed_before_it(self):
        # Projected 900 is already under the old statement (1,000 - 50), but the
        # next statement shows about 900: pay 50 + that bill's interest (18).
        from financial_planner.usage_plan import statement_floor
        self.card.current_balance = Decimal("900")
        f = statement_floor(self.card, interest_in_balance=True)
        self.assertEqual((f["floor"], f["aim"]), (Decimal("68"), Decimal("850")))

    def test_no_floor_when_below_statement(self):
        from financial_planner.usage_plan import statement_floor
        self.card.current_balance = Decimal("900")
        self.card.save()
        self.assertIsNone(statement_floor(self.card))

    def test_at_the_statement_balance_it_still_pays_interest_and_50(self):
        from financial_planner.usage_plan import statement_floor
        self.card.current_balance = Decimal("1000")
        self.card.save()
        f = statement_floor(self.card)                            # next bill's interest: 1,000 x 2% = 20
        self.assertEqual(f["floor"], Decimal("70"))

    def test_planner_uses_it_with_avalanche_too(self):
        from financial_planner.models import ChecklistItem, MonthlyPlan
        from financial_planner.services import sync_month_checklist
        with mock.patch("django.utils.timezone.localdate", return_value=date(2026, 12, 2)):
            sync_month_checklist(MonthlyPlan.objects.create(user=self.user, year=2026, month=12))
        row = ChecklistItem.objects.get(monthly_plan__user=self.user, category="debt_min", linked_debt=self.card)
        self.assertEqual(row.amount, Decimal("274"))            # 1,200 + 24 interest -> 950
        self.assertIn("$50 below statement", row.label)

    def test_mark_paid_without_changing_the_balance(self):
        from financial_planner.models import ChecklistItem, MonthlyPlan
        from financial_planner.services import sync_month_checklist
        sync_month_checklist(MonthlyPlan.objects.create(user=self.user, year=2026, month=12))
        row = ChecklistItem.objects.get(monthly_plan__user=self.user, category="debt_min", linked_debt=self.card)
        api = APIClient()
        api.force_authenticate(self.user)
        r = api.post(f"/api/fp/checklist/{row.id}/toggle/", {"adjust_balance": False}, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        row.refresh_from_db(); self.card.refresh_from_db()
        self.assertTrue(row.is_completed)
        self.assertEqual(self.card.current_balance, Decimal("1200"))

    def test_card_payments_plan_uses_it(self):
        from .advisor import plan_card_payments
        with mock.patch("django.utils.timezone.localdate", return_value=date(2026, 11, 20)):
            r = plan_card_payments(self.user)
            card = r["cards"][0]
            self.assertEqual(card["fifty_below_statement"]["pay_at_least_this_month"], "274.00")
            self.assertEqual(r["needed_this_month"], "274.00")
            self.assertTrue(all(Decimal(p["this_month"][0]["pay"]) >= Decimal("274") for p in r["plans"]))
            self.assertIn("warning", plan_card_payments(self.user, monthly_budget=100))     # covers the minimum, not the rule

    def test_month_by_month_adds_interest_after_this_month(self):
        from financial_planner.usage_plan import UsageTarget, month_by_month
        UsageTarget.objects.create(user=self.user, month=date(2026, 12, 1), target=55)
        UsageTarget.objects.create(user=self.user, month=date(2027, 1, 1), target=50)
        rows = month_by_month([self.card], list(UsageTarget.objects.filter(user=self.user)), date(2026, 12, 2))
        dec, jan = rows
        self.assertEqual(dec["interest_added"], "0")             # already in the Planner balance
        self.assertEqual(dec["pay_off"], "100")                    # 1,200 -> 1,100 (55% of 2,000)
        self.assertEqual(jan["interest_added"], "22.00")           # 2% of 1,100
        self.assertEqual(jan["pay_off"], "122")                    # 1,122 -> 1,000 (50%)


class EncouragementTests(TestCase):
    def test_lines_and_brief(self):
        from .encourage import LINES, encouragement, thought_for_today
        from .tools import get_daily_brief, get_encouragement
        user = get_user_model().objects.create_user(email="enc@example.test", username="enc", password="x-Test-12345")
        two = thought_for_today(date(2026, 12, 2))
        self.assertEqual(len(two), 2)
        self.assertNotEqual(thought_for_today(date(2026, 12, 2)), thought_for_today(date(2026, 12, 3)))
        e = encouragement("drinking", date(2026, 12, 2))
        self.assertEqual(len(e["lines"]), 3)
        self.assertTrue(all(line in LINES["drinking"] for line in e["lines"]))
        self.assertIn("9-8-8", " ".join(encouragement("mind")["tips"]))
        r = get_encouragement(user, topic="smoking")
        self.assertTrue(r["ok"])
        self.assertIn("smoke_free_streak_days", r)
        brief = get_daily_brief(user)
        self.assertEqual(len(brief["thought_for_today"]), 2)
        self.assertIn("streak", brief["smoke_free"])


class NextMonthPlanToolTests(TestCase):
    def test_aurora_sees_next_months_plan(self):
        from financial_planner.models import Debt, RecurringItem
        from .tools import TOOL_HANDLERS
        user = get_user_model().objects.create_user(email="nmp@example.test", username="nmp", password="x-Test-12345")
        RecurringItem.objects.create(user=user, label="Pay", amount=3000, category="income", due_day=15)
        RecurringItem.objects.create(user=user, label="Rent", amount=900, category="fixed_expense", due_day=1)
        Debt.objects.create(user=user, name="Card", debt_type="credit_card", current_balance=500, credit_limit=1000,
                            annual_interest_rate=20, minimum_payment=25, due_day=10)
        r = TOOL_HANDLERS["get_next_month_plan"](user)
        self.assertTrue(r["ok"])
        labels = {p["label"] for p in r["payments"]}
        self.assertIn("Rent", labels)
        self.assertTrue(any(l.startswith("Card") for l in labels))
        self.assertEqual(r["income_total"], "3000.00")
        self.assertIsNotNone(r["debt_payments_total"])

    def test_aurora_sees_the_analytics_breakdown(self):
        from expenses.models import Account, Statement, StatementTransaction
        from .tools import TOOL_HANDLERS
        user = get_user_model().objects.create_user(email="mb@example.test", username="mb", password="x-Test-12345")
        acct = Account.objects.create(user=user, name="Chq", kind="chequing")
        st = Statement.objects.create(user=user, account=acct, filename="c.pdf", period_start="2026-11-01", period_end="2026-11-30")
        StatementTransaction.objects.create(user=user, statement=st, account=acct, date="2026-11-04", description="GROCER",
                                            title="Grocer", amount=-40, kind="skipped", category="Food & Dining")
        r = TOOL_HANDLERS["get_month_breakdown"](user, month="2026-11")
        self.assertEqual((r["month"], r["spent"]), ("2026-11", "40.00"))
        spending = next(s for s in r["sections"] if s["title"] == "Spending by category")
        self.assertEqual(spending["groups"][0], {"name": "Food & Dining", "total": "40.00", "count": 1})


class ExchangeRateToolTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="fx@example.test", username="fx", password="x-Test-12345")

    def test_uses_the_apps_rates_and_converts(self):
        from .tools import get_exchange_rates
        from .views import _client_rates
        ctx = _client_rates({"rates": {"CAD": 1, "INR": 62.5, "USD": 0.72, "bad!": 3, "EUR": -1}, "rates_time": "2026-12-08T10:00:00Z"})
        self.assertEqual(set(ctx["rates"]), {"CAD", "INR", "USD"})
        r = get_exchange_rates(self.user, currencies=["INR"], amount=50000, from_currency="INR", to_currency="CAD", _ctx=ctx)
        self.assertEqual(r["rates"], [{"currency": "INR", "per_1_cad": 62.5, "cad_per_1": 0.016}])
        self.assertEqual(r["converted"]["result"], 800.0)
        self.assertEqual(r["source"], "the app's live rates")

    def test_falls_back_to_the_server_and_says_when_it_cant(self):
        from unittest import mock
        from .tools import get_exchange_rates
        with mock.patch("assistant.tools._server_rates", return_value=None):
            self.assertFalse(get_exchange_rates(self.user, _ctx={})["ok"])
        with mock.patch("assistant.tools._server_rates", return_value={"USD": 0.7}):
            r = get_exchange_rates(self.user, currencies=["usd"], _ctx={})
        self.assertEqual(r["rates"][0]["per_1_cad"], 0.7)


class PlannerPageToolsTests(TestCase):
    """Aurora sees the Cash flow, India transfers, Outlook and Net worth pages."""

    def setUp(self):
        from datetime import date as _date
        from decimal import Decimal as D
        from django.contrib.auth import get_user_model
        from financial_planner.models import RecurringItem
        self.user = get_user_model().objects.create_user(email="pt@example.test", username="pt", password="x-Test-12345")
        RecurringItem.objects.create(user=self.user, label="Pay", amount=D("2000"), category="income",
                                     frequency="biweekly", anchor_date=_date(2026, 1, 2))
        RecurringItem.objects.create(user=self.user, label="Rent", amount=D("900"), due_day=1, category="fixed_expense")
        RecurringItem.objects.create(user=self.user, label="Home RD", amount=D("80"), due_day=10, category="fixed_expense",
                                     original_amount=D("5000"), original_currency="INR")

    def test_cash_flow_a_year_ahead_by_paycheque(self):
        from assistant.tools import get_cash_flow
        out = get_cash_flow(self.user, days=366, balance=500, keep_at_least=100)
        self.assertTrue(out["ok"])
        self.assertGreater(len(out["paycheques"]), 20)
        p = out["paycheques"][1]
        for k in ("payday", "after_pay", "lowest", "left_before_next_pay", "safe_to_spend"):
            self.assertIn(k, p)
        self.assertEqual(out["keep_at_least"], "100.00")

    def test_india_outlook_and_net_worth(self):
        from assistant.tools import get_debt_outlook, get_india_transfers, get_net_worth
        india = get_india_transfers(self.user, _ctx={"rates": {"INR": 62.5}})
        self.assertTrue(india["ok"])
        self.assertEqual(india["payments"][0]["label"], "Home RD")
        self.assertTrue(get_debt_outlook(self.user, budget=500)["ok"])
        self.assertTrue(get_net_worth(self.user)["ok"])


class RecurringInCurrencyTests(TestCase):
    """Aurora saves a rupee payment in rupees, so it joins Transfers to India."""

    def test_update_to_rupees_joins_india_transfers(self):
        from datetime import date as _date
        from decimal import Decimal as D
        from unittest import mock
        from django.contrib.auth import get_user_model
        from financial_planner.fx import save_rates
        from financial_planner.india import rupee_payments
        from financial_planner.models import RecurringItem
        from assistant.tools import add_recurring_payment, update_recurring_payment
        user = get_user_model().objects.create_user(email="rc@example.test", username="rc", password="x-Test-12345")
        save_rates({"INR": 62.5}, user)
        RecurringItem.objects.create(user=user, label="Money home", amount=D("150"), due_day=15, category="transfer")
        with mock.patch("financial_planner.fx._fetch"):
            out = update_recurring_payment(user, "Money home", amount=10000, currency="INR")
            self.assertTrue(out["ok"], out)
            rec = RecurringItem.objects.get(label="Money home")
            self.assertEqual((rec.amount, rec.original_amount, rec.original_currency), (D("160.00"), D("10000"), "INR"))
            self.assertIn("Money home", [p["label"] for p in rupee_payments(user, _date(2026, 3, 1))])
            self.assertTrue(add_recurring_payment(user, "Phone home", 625, due_day=3, currency="inr")["ok"])
            self.assertEqual(RecurringItem.objects.get(label="Phone home").amount, D("10.00"))
            update_recurring_payment(user, "Phone home", currency="CAD")
            self.assertEqual(RecurringItem.objects.get(label="Phone home").original_currency, "")
