from datetime import date, datetime, timezone as tz
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from expenses.models import Account
from .models import Debt, EmergencyFund, Investment, MonthChange, RecurringItem
from .services import _desired_items
from .shortfall import check

TODAY = date(2026, 12, 19)


@mock.patch("financial_planner.fx._fetch")
class ShortfallTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="sf@example.test", username="sf", password="x-Test-12345")
        Account.objects.create(user=self.user, name="Chequing", kind="chequing", current_balance=D("400"),
                               balance_updated_at=datetime(2026, 12, 19, 9, tzinfo=tz.utc))
        RecurringItem.objects.create(user=self.user, label="Salary", amount=D("1400"), frequency="biweekly",
                                     anchor_date=date(2027, 1, 8), category="income")
        self.rent = RecurringItem.objects.create(user=self.user, label="Rent", amount=D("2000"), due_day=2,
                                                 category="fixed_expense")
        save = RecurringItem.objects.create(user=self.user, label="Fund savings", amount=D("100"), due_day=1,
                                            category="fixed_expense")
        Investment.objects.create(user=self.user, kind="rd", name="Fund savings", currency="CAD", start_date=date(2026, 1, 1),
                                  payment=D("100"), payment_frequency="monthly", rate=D("0"), in_emergency_fund=True,
                                  recurring_item=save)
        EmergencyFund.objects.create(user=self.user, target_amount=D("5000"), current_balance=D("2000"))

    def test_finds_the_gap_and_tries_each_way(self, _fetch):
        r = check(self.user, TODAY)
        self.assertEqual(r["short"]["date"], "2027-01-02")                   # rent takes it below zero
        kinds = {o["kind"]: o for o in r["options"]}
        self.assertEqual(kinds["pause_fund"]["frees"], "100.00")
        self.assertEqual(kinds["pause_fund"]["pays_less"], "100.00")             # out of January's payments
        self.assertEqual(kinds["move_bill"]["pays_less"], "0.00")                # rent still paid in January
        self.assertTrue(kinds["move_bill"]["covers"])                          # rent on payday Jan 8
        self.assertEqual(kinds["move_bill"]["day"], 8)
        self.assertFalse(kinds["from_fund"]["can_apply"])
        self.assertFalse(MonthChange.objects.exists())                         # trying saves nothing

    def test_picking_one_changes_only_that_month_and_undo_puts_it_back(self, _fetch):
        api = APIClient()
        api.force_authenticate(self.user)
        opt = next(o for o in check(self.user, TODAY)["options"] if o["kind"] == "move_bill")
        api.post("/api/fp/shortfall/", {"month": opt["month"], "changes": opt["changes"]}, format="json")
        jan = {f["label"]: f["due_day"] for _, f in _desired_items(self.user, 2027, 1)[0]}
        feb = {f["label"]: f["due_day"] for _, f in _desired_items(self.user, 2027, 2)[0]}
        self.assertIn(8, [d for label, d in jan.items() if label.startswith("Rent")])
        self.assertEqual(feb["Rent"], 2)
        self.rent.refresh_from_db()
        self.assertEqual(self.rent.due_day, 2)                                # the item itself isn't changed
        r = api.delete(f"/api/fp/shortfall/{MonthChange.objects.get().pk}/")
        self.assertEqual(r.status_code, 200)
        self.assertFalse(MonthChange.objects.exists())

    def test_card_minimums_and_paused_deposits(self, _fetch):
        Debt.objects.create(user=self.user, name="Visa", debt_type="credit_card", current_balance=D("3000"),
                            credit_limit=D("5000"), annual_interest_rate=D("20"), minimum_payment=D("75"), due_day=5)
        MonthChange.objects.create(user=self.user, year=2027, month=1, kind="cards_minimum")
        MonthChange.objects.create(user=self.user, year=2027, month=1, kind="pause_fund")
        items = _desired_items(self.user, 2027, 1)[0]
        card = [f for _, f in items if f.get("linked_debt") is not None]
        self.assertEqual([(f["amount"], f["label"]) for f in card], [(D("75"), "Visa minimum payment (this month only)")])
        self.assertFalse(any(f["label"] == "Fund savings" for _, f in items))

    def test_a_trip_is_checked_before_booking(self, _fetch):
        Account.objects.filter(user=self.user).update(current_balance=D("2000"))
        self.assertIsNone(check(self.user, TODAY)["short"])
        r = check(self.user, TODAY, trip=(date(2027, 1, 1), date(2027, 1, 30), "India"))
        self.assertIsNotNone(r["short"])                                       # no salary on Jan 8 or 22
        self.assertIsNone(check(self.user, TODAY)["short"])                    # nothing booked

    def test_reminders_and_upcoming_warn(self, _fetch):
        from .reminder_email import has_news, subject
        from .reminders import build_reminders
        r = build_reminders(self.user, today=TODAY)
        self.assertEqual(r["short"]["date"], "2027-01-02")
        self.assertTrue(has_news(r))
        self.assertIn("short", subject(r))

    def test_no_balance_known_means_no_warning(self, _fetch):
        Account.objects.filter(user=self.user).delete()
        r = check(self.user, TODAY)
        self.assertIsNone(r["short"])
        self.assertTrue(r["no_balance"])

    def test_aurora_tools(self, _fetch):
        from assistant.tools import MUTATING_TOOLS, TOOL_HANDLERS
        self.assertIn("fix_shortfall", MUTATING_TOOLS)
        self.assertNotIn("get_shortfall", MUTATING_TOOLS)
        r = TOOL_HANDLERS["undo_shortfall_fix"](self.user, month="2027-01")
        self.assertTrue(r["ok"])
