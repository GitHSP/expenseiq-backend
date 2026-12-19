"""Aurora answers from the same code as the pages: each tool's numbers match its page's,
and the pages that list upcoming payments agree with each other (the shared schedule)."""
from datetime import date, timedelta
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from financial_planner.models import Debt, Investment, RecurringItem


class AuroraMatchesThePagesTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="pa@example.test", username="pa", password="x-Test-12345")
        self.api = APIClient()
        self.api.force_authenticate(self.user)
        RecurringItem.objects.create(user=self.user, label="Pay", amount=D("2100"), category="income",
                                     frequency="biweekly", anchor_date=date(2026, 1, 2))
        RecurringItem.objects.create(user=self.user, label="Side gig", amount=D("150"), category="income",
                                     frequency="biweekly", anchor_date=date(2026, 1, 9))
        RecurringItem.objects.create(user=self.user, label="Rent", amount=D("900"), due_day=1, category="fixed_expense")
        RecurringItem.objects.create(user=self.user, label="Phone", amount=D("60"), due_day=18, category="auto_debit",
                                     is_auto_debit=True)
        home = RecurringItem.objects.create(user=self.user, label="Money home", amount=D("160"), due_day=12,
                                            category="transfer", original_amount=D("10000"), original_currency="INR")
        Investment.objects.create(user=self.user, kind="rd", name="Home RD", currency="INR", start_date=date(2026, 1, 12),
                                  payment=D("10000"), rate=D("7"), months=24, recurring_item=home)
        Debt.objects.create(user=self.user, name="Visa", debt_type="credit_card", current_balance=D("1200"),
                            annual_interest_rate=D("20"), minimum_payment=D("40"), due_day=22, credit_limit=D("3000"))
        for p in (mock.patch("financial_planner.fx._fetch"),):
            p.start()
            self.addCleanup(p.stop)
        from financial_planner.fx import save_rates
        save_rates({"INR": 62.5}, self.user)
        self.today = date(2026, 3, 5)
        now = mock.patch("financial_planner.day_views.local_now",
                         return_value=__import__("datetime").datetime(2026, 3, 5, 9, 0))
        now.start()
        self.addCleanup(now.stop)

    def test_cash_flow_tool_matches_the_page(self):
        from assistant.tools import get_cash_flow
        from financial_planner.cashflow import build_cashflow
        page = build_cashflow(self.user, balance=D("800"), today=self.today, end=self.today + timedelta(days=120))
        tool = get_cash_flow(self.user, to_date=(self.today + timedelta(days=120)).isoformat(), balance=800)
        self.assertEqual([(p["payday"], p["safe_to_spend"], p["lowest"]) for p in tool["paycheques"]],
                         [(p["date"], str(D(p["safe"]).quantize(D("0.01"))), str(D(p["lowest"]).quantize(D("0.01"))))
                          for p in page["periods"]])
        self.assertEqual(tool["lowest"]["balance"], str(D(page["lowest"]).quantize(D("0.01"))))

    def test_india_before_payday_savings_and_net_worth_tools_match_the_pages(self):
        from assistant import tools
        india = self.api.get("/api/fp/india-transfers/?inr_per_cad=62.5").json()
        mine = tools.get_india_transfers(self.user, _ctx={"rates": {"INR": 62.5}})
        self.assertEqual(mine["months"], india["months"])
        self.assertEqual(self.api.get("/api/fp/before-payday/").json()["items"],
                         tools.get_before_payday(self.user)["items"])
        self.assertEqual(self.api.get("/api/fp/savings-overview/").json()["savings"],
                         __import__("json").loads(__import__("json").dumps(tools.get_savings_overview(self.user)["savings"], default=str)))
        nw = self.api.get("/api/fp/net-worth/").json()
        self.assertEqual(nw["debts"], tools.get_net_worth(self.user)["debts"])

    def test_paydays_are_the_main_paycheque_everywhere(self):
        from financial_planner.paydates import next_payday
        from financial_planner.schedule import paydays
        days = [d for d, _ in paydays(self.user, self.today, self.today + timedelta(days=60), self.today)]
        self.assertEqual(next_payday(self.user, self.today), days[0])
        self.assertTrue(all((d - date(2026, 1, 2)).days % 14 == 0 for d in days))      # never the side gig

    def test_reminders_list_what_cash_flow_takes_out(self):
        from financial_planner.cashflow import build_cashflow
        from financial_planner.reminders import _due_soon
        due = {(r["date"], r["label"], D(r["amount"])) for r in _due_soon(self.user, self.today, 31)}
        flow = build_cashflow(self.user, balance=D("800"), today=self.today, end=self.today + timedelta(days=31))
        out = {(e["date"], e["label"], -D(e["amount"])) for e in flow["events"] if D(e["amount"]) < 0 and not e["no_due_day"]}
        self.assertEqual(due, out)


class EveryPageHasAnAuroraToolTests(TestCase):
    """Each Planner page Aurora is meant to see has a tool, registered and described."""

    PAGES = {"cash-flow": "get_cash_flow", "india-transfers": "get_india_transfers", "before-payday": "get_before_payday",
             "outlook": "get_debt_outlook", "net-worth": "get_net_worth", "savings-overview": "get_savings_overview",
             "emergency-fund": "update_emergency_fund", "card-status": "get_card_status", "investments": "get_investments", "premium-check": "check_premiums", "forecast": "get_forecast",
             "goals": "list_goals"}

    def test_registered_and_described(self):
        from assistant.tools import TOOL_HANDLERS, TOOL_SCHEMAS as TOOLS
        described = {t["name"] for t in TOOLS}
        for page, tool in self.PAGES.items():
            self.assertIn(tool, TOOL_HANDLERS, page)
            self.assertIn(tool, described, page)


class NextMonthCardsTests(TestCase):
    """Next month's card usage: Aurora sees the Planner's own breakdown, and a payment
    ticked after the balance was set by hand isn't taken off twice."""

    def test_breakdown_and_no_double_count(self):
        from unittest import mock
        from assistant.tools import get_card_status, toggle_checklist_item
        from financial_planner.services import get_or_create_month_plan, projected_balances
        from financial_planner.usage_plan import set_strategy
        user = get_user_model().objects.create_user(email="nm@example.test", username="nm", password="x-Test-12345")
        RecurringItem.objects.create(user=user, label="Pay", amount=D("3000"), category="income", due_day=1)
        card = Debt.objects.create(user=user, name="Card A", debt_type="credit_card", current_balance=D("4750"),
                                   credit_limit=D("5000"), annual_interest_rate=D("0"), minimum_payment=D("100"), due_day=20)
        today = date(2026, 12, 12)
        with mock.patch("django.utils.timezone.localdate", return_value=today), \
                mock.patch("financial_planner.day_views.local_now",
                           return_value=__import__("datetime").datetime(2026, 12, 12, 9, 0)), \
                mock.patch("assistant.tools.date") as d:
            d.today.return_value = today
            d.side_effect = lambda *a, **k: date(*a, **k)
            set_strategy(user, "usage", today)
            get_or_create_month_plan(user, 2026, 12)
            nm = get_card_status(user)["next_month"]
            self.assertEqual(nm["cards"][0]["still_to_pay_this_month"][0]["amount"], "250.00")
            self.assertEqual(nm["cards"][0]["start_of_next_month"], "4500.00")
            # Paid it, and the balance was already set to after it: tick without lowering again.
            card.current_balance = D("4500")
            card.save()
            toggle_checklist_item(user, "Card A", balance_already_updated=True)
            card.refresh_from_db()
            self.assertEqual(card.current_balance, D("4500"))
            self.assertEqual(projected_balances(user, today)[card.id], D("4500"))


class CardPlanMatchesThePlannerTests(TestCase):
    """The card plan's month-by-month list pays what the Planner will ask for."""

    def test_months_match_the_planner(self):
        from unittest import mock
        from financial_planner.services import get_or_create_month_plan, preview_next_month
        from financial_planner.usage_plan import card_status, set_strategy
        user = get_user_model().objects.create_user(email="cp@example.test", username="cp", password="x-Test-12345")
        RecurringItem.objects.create(user=user, label="Pay", amount=D("3000"), category="income", due_day=1)
        Debt.objects.create(user=user, name="Card A", debt_type="credit_card", current_balance=D("4750"),
                            credit_limit=D("5000"), annual_interest_rate=D("20"), minimum_payment=D("100"), due_day=20)
        Debt.objects.create(user=user, name="Card B", debt_type="credit_card", current_balance=D("0"),
                            credit_limit=D("1000"), annual_interest_rate=D("20"), minimum_payment=D("0"), due_day=10)
        today = date(2026, 12, 12)
        with mock.patch("django.utils.timezone.localdate", return_value=today):
            set_strategy(user, "usage", today)
            get_or_create_month_plan(user, 2026, 12)
            months = card_status(user, today)["months"]
            nxt = preview_next_month(user, today)
        jan = sum((r["amount"] for r in nxt["payments"] if r["category"] in ("debt_min", "debt_extra")), D("0"))
        self.assertEqual(months[1]["month"], "2027-01")
        self.assertEqual(D(months[1]["pay_off"]), jan.quantize(D("1"), rounding="ROUND_UP"))
        self.assertAlmostEqual(months[1]["usage_after"], nxt["card_usage"]["after"], places=0)
        self.assertGreater(len(months), 12)            # still goes on past the Planner's 12 months


class HandSetBalanceTests(TestCase):
    """Ticked "paid, balance not changed" and then the balance typed in (by hand or
    Aurora) with the payment already off: next month doesn't take it off again."""

    def test_typed_balance_has_the_payment(self):
        from unittest import mock
        from activity.context import activity_context
        from financial_planner.models import ChecklistItem
        from financial_planner.services import (get_or_create_month_plan, projected_balances,
                                                toggle_checklist_item)
        user = get_user_model().objects.create_user(email="hs@example.test", username="hs", password="x-Test-12345")
        card = Debt.objects.create(user=user, name="Card A", debt_type="credit_card", current_balance=D("1000"),
                                   credit_limit=D("2000"), annual_interest_rate=D("0"), minimum_payment=D("100"), due_day=20)
        today = date(2026, 12, 12)
        with mock.patch("django.utils.timezone.localdate", return_value=today):
            plan, _ = get_or_create_month_plan(user, 2026, 12)
            item = ChecklistItem.objects.get(monthly_plan=plan, linked_debt=card)
            toggle_checklist_item(item, adjust=False)           # paid; waiting for the statement
            self.assertEqual(projected_balances(user, today)[card.id], D("1000") - item.amount)
            with activity_context(source="assistant"):
                card.current_balance = D("1000") - item.amount   # typed in, payment already off
                card.save()
            self.assertEqual(projected_balances(user, today)[card.id], D("1000") - item.amount)


class NewToolsMatchThePagesTests(TestCase):
    """The emergency fund, afford-to-invest and fund screener tools give what the pages show."""

    def test_same_numbers(self):
        from financial_planner.models import EmergencyFund
        from .tools import get_emergency_fund, get_fund_screener, get_invest_room
        user = get_user_model().objects.create_user(email="nt@example.test", username="nt", password="x-Test-12345")
        api = APIClient()
        api.force_authenticate(user)
        RecurringItem.objects.create(user=user, label="Pay", amount=D("2000"), category="income",
                                     frequency="biweekly", anchor_date=date(2026, 1, 2))
        RecurringItem.objects.create(user=user, label="Rent", amount=D("1200"), due_day=1, category="fixed_expense")
        EmergencyFund.objects.create(user=user, target_amount=D("3000"))
        Investment.objects.create(user=user, kind="portfolio", name="TFSA", currency="CAD", start_date=date(2026, 1, 2),
                                  payment=D("60"), payment_frequency="biweekly", in_emergency_fund=True,
                                  holdings=[{"symbol": "XBB.TRT", "target": 100}])
        page = api.get("/api/fp/emergency-fund/").data
        tool = get_emergency_fund(user)
        self.assertEqual(tool["forecast"], page["forecast"])
        self.assertEqual(D(tool["balance"]), D(page["current_balance"]))
        self.assertEqual(D(get_invest_room(user)["safe_monthly"]), D(api.get("/api/fp/invest-room/").data["safe_monthly"]))
        self.assertEqual(get_fund_screener(user)["funds"], api.get("/api/fp/funds/").data["funds"])
        from .tools import get_investments
        inv = get_investments(user, name="TFSA")["investments"][0]
        self.assertEqual(inv["holdings"]["rows"][0]["symbol"], "XBB.TRT")
