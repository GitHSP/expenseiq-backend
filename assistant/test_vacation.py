from datetime import date
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase

from financial_planner.models import Debt, ExchangeRate, RecurringItem
from financial_planner.vacation import merge, parse_request, plan
from .quick import answer

TODAY = date(2026, 12, 15)


class TripRequestTests(TestCase):
    def test_reads_dates_people_fares_and_budgets(self):
        p = parse_request("plan my vacation to India from Mar 3 to Mar 24", TODAY)
        self.assertEqual((p["destination"], p["start"], p["end"]), ("india", date(2027, 3, 3), date(2027, 3, 24)))
        p = parse_request("plan a trip to kerala march 3-24, 2 people, ticket $1450 each", TODAY)
        self.assertEqual((p["start"], p["end"], p["travellers"], p["ticket"]), (date(2027, 3, 3), date(2027, 3, 24), 2, Decimal("1450")))
        p = parse_request("vacation to dubai 3rd april for 2 weeks budget 300 aed a day", TODAY)
        self.assertEqual((p["destination"], p["end"], p["daily"], p["daily_currency"]), ("uae", date(2027, 4, 17), Decimal("300"), "AED"))
        p = parse_request("plan my vacation to india dec 20 to jan 10, ₹3000 a day", TODAY)
        self.assertEqual((p["start"], p["end"], p["daily_currency"]), (date(2026, 12, 20), date(2027, 1, 10), "INR"))
        p = parse_request("me and my wife going to london may 5 to may 20, fares 1,800 total", TODAY)
        self.assertEqual((p["destination"], p["travellers"], p["ticket"], p["ticket_total"]), ("uk", 2, Decimal("1800"), True))
        self.assertIsNone(parse_request("plan my vacation to india", TODAY)["start"])

    def test_follow_ups_update_the_plan(self):
        m = merge(["plan my vacation to india mar 3 to mar 24", "ticket is $1450", "budget ₹2000 a day", "leave mar 5 instead"], TODAY)
        self.assertEqual((m["start"], m["end"], m["ticket"], m["daily"]), (date(2027, 3, 5), date(2027, 3, 26), Decimal("1450"), Decimal("2000")))


@mock.patch("financial_planner.fx._fetch")
class VacationPlanTests(TestCase):
    def setUp(self):
        from financial_planner.citizen_models import CitizenProfile
        from financial_planner.models import EmergencyFund
        self.user = get_user_model().objects.create_user(email="vac@example.test", username="vac", password="x-Test-12345")
        RecurringItem.objects.create(user=self.user, label="Pay", amount=Decimal("4000"), due_day=15, category="income")
        RecurringItem.objects.create(user=self.user, label="Rent", amount=Decimal("1500"), due_day=1, category="fixed_expense")
        RecurringItem.objects.create(user=self.user, label="Groceries", amount=Decimal("300"), due_day=10, category="fixed_expense")
        RecurringItem.objects.create(user=self.user, label="Phone (Rogers)", amount=Decimal("60"), due_day=20, category="fixed_expense")
        Debt.objects.create(user=self.user, name="Visa", current_balance=Decimal("500"), credit_limit=Decimal("2000"),
                            annual_interest_rate=Decimal("20"), minimum_payment=Decimal("25"), due_day=28)
        EmergencyFund.objects.create(user=self.user, target_amount=Decimal("5000"), current_balance=Decimal("6000"))
        ExchangeRate.objects.create(code="INR", per_cad=Decimal("61.5"))
        CitizenProfile.objects.create(user=self.user, pr_date=date(2024, 1, 1))

    def test_trip_within_canada(self, _fetch):
        p = plan(self.user, "vancouver", date(2027, 3, 3), date(2027, 3, 24), today=TODAY)
        self.assertTrue(p["ok"])
        self.assertEqual(p["tickets"]["total"], "500.00")                 # usual fare (March isn't busy)
        self.assertEqual(p["spending"]["cad"], "3570.00")                  # $170 a day × 21
        self.assertEqual(p["extras"], "407.00")
        self.assertEqual(p["trip_total"], "4477.00")
        self.assertEqual([b["label"] for b in p["home"]["bills"]], ["Phone"])     # groceries left out, notes trimmed
        self.assertEqual([b["label"] for b in p["home"]["left_out"]], ["Groceries"])
        self.assertEqual(p["home"]["pay_total"], "4000.00")
        self.assertEqual(p["home"]["short"], "0.00")
        f = p["funding"]
        self.assertEqual(Decimal(f["after_trip"]), Decimal(f["at_leave"]) - Decimal("4477.00"))
        self.assertIsNone(p["citizenship"])                               # in Canada: no days away

    def test_trip_to_india_in_busy_season(self, _fetch):
        p = plan(self.user, "India", date(2026, 12, 20), date(2027, 1, 10), today=TODAY)
        self.assertTrue(p["peak"])
        self.assertEqual(p["tickets"]["per_person"], "2400")
        self.assertEqual(p["spending"]["total_local"], "52500.00")
        self.assertEqual(p["spending"]["cad"], "853.66")                   # ₹52,500 at 61.5
        self.assertEqual(p["citizenship"]["away_days"], 20)
        self.assertTrue(any("busy season" in t for t in p["suggestions"]))
        self.assertTrue(any("travel medical insurance" in t for t in p["suggestions"]))
        mine = plan(self.user, "India", date(2026, 12, 20), date(2027, 1, 10), ticket=Decimal("1450"),
                    daily=Decimal("2000"), daily_currency="INR", today=TODAY)
        self.assertEqual((mine["tickets"]["source"], mine["tickets"]["total"]), ("yours", "1450.00"))
        self.assertEqual(mine["spending"]["source"], "yours")
        self.assertFalse(plan(self.user, "Atlantis", date(2027, 3, 3), date(2027, 3, 9), today=TODAY)["ok"])
        self.assertFalse(plan(self.user, "India", date(2027, 3, 9), date(2027, 3, 3), today=TODAY)["ok"])

    def test_first_two_weeks_back_and_fund_on_return(self, _fetch):
        p = plan(self.user, "vancouver", date(2027, 3, 3), date(2027, 3, 24), today=TODAY)
        self.assertEqual(p["back"]["until"], "2027-04-07")
        self.assertIn("Rent", [b["label"] for b in p["back"]["bills"]])         # Apr 1, after you're back
        self.assertEqual(p["back"]["pay_total"], "0.00")                        # next pay is Apr 15
        self.assertEqual(Decimal(p["back"]["short"]), Decimal(p["back"]["bills_total"]))
        self.assertGreaterEqual(Decimal(p["funding"]["at_return"]), Decimal(p["funding"]["after_trip"]))

    def test_suggests_a_length_from_the_fund(self, _fetch):
        from financial_planner.vacation import afford_days
        self.assertEqual(afford_days(Decimal("1100"), Decimal("500"), Decimal("50")), 10)   # 1000 - 500 = 500 / 50
        p = plan(self.user, "India", date(2027, 3, 3), None, today=TODAY)
        self.assertEqual(p["suggested_days"]["days"], 30)                    # the fund covers more; capped at 30
        self.assertEqual(p["end"], "2027-04-02")
        r = answer(self.user, "how many days can I go to India from Mar 3", today=TODAY)
        self.assertEqual(r["intent"], "vacation")
        self.assertIn("You didn't say how long", r["reply"])

    def test_aurora_answers_and_follow_ups(self, _fetch):
        r = answer(self.user, "plan my vacation to India from Mar 3 to Mar 24", today=TODAY)
        self.assertEqual(r["intent"], "vacation")
        self.assertIn("India, Mar 3 – Mar 24, 2027", r["reply"])
        self.assertEqual(r["charts"][0]["plan"]["destination"], "India")
        self.assertEqual(r["charts"][0]["headline"]["label"], "Trip cost")
        history = [{"role": "user", "content": "plan my vacation to India from Mar 3 to Mar 24"},
                   {"role": "assistant", "content": "…"}]
        r = answer(self.user, "ticket is $1450", today=TODAY, history=history)
        self.assertEqual(r["charts"][0]["plan"]["tickets"]["source"], "yours")
        self.assertEqual(r["charts"][0]["plan"]["tickets"]["total"], "1450.00")
        r = answer(self.user, "me and my wife, fares 3000 total", today=TODAY, history=history)
        self.assertEqual(r["charts"][0]["plan"]["tickets"]["per_person"], "1500.00")
        self.assertEqual(r["charts"][0]["plan"]["travellers"], 2)
        self.assertIn("Which dates", answer(self.user, "plan my vacation to India", today=TODAY)["reply"])
        # Without a trip being planned, these aren't about a vacation.
        self.assertNotEqual((answer(self.user, "how much did I spend on travel", today=TODAY) or {}).get("intent"), "vacation")

    def test_the_ai_tool(self, _fetch):
        from .tools import plan_vacation
        r = plan_vacation(self.user, "India", "2027-03-03", "2027-03-24")
        self.assertTrue(r["ok"])
        self.assertIn("Trip to India", r["plan_text"])
        self.assertIn("for the trip", r["summary"])
        self.assertEqual(r["chart"]["kind"], "vacation")
        self.assertFalse(plan_vacation(self.user, "India", "soon", "later")["ok"])


@mock.patch("financial_planner.fx._fetch")
class LeaveOutTests(TestCase):
    """Leaving a bill out changes the plan only, never the Planner."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(email="lo@example.test", username="lo", password="x-Test-12345")
        RecurringItem.objects.create(user=self.user, label="Pay", amount=Decimal("4000"), due_day=15, category="income")
        self.pass_ = RecurringItem.objects.create(user=self.user, label="Transit pass", amount=Decimal("156"), due_day=5,
                                                  category="fixed_expense")
        RecurringItem.objects.create(user=self.user, label="Phone", amount=Decimal("60"), due_day=20, category="fixed_expense")
        self.history = [{"role": "user", "content": "plan my vacation to vancouver from Mar 3 to Mar 24"},
                        {"role": "assistant", "content": "…"}]

    def test_reads_leave_outs(self, _fetch):
        from financial_planner.vacation import parse_request
        self.assertEqual(parse_request("leave out the transit pass and education loan from the plan", TODAY)["skip"],
                         ["transit pass", "education loan"])
        self.assertEqual(parse_request("don't count my transit pass payment", TODAY)["skip"], ["transit pass"])

    def test_leave_out_follow_up(self, _fetch):
        before = plan(self.user, "vancouver", date(2027, 3, 3), date(2027, 3, 24), today=TODAY)
        self.assertEqual([b["label"] for b in before["home"]["bills"]], ["Transit pass", "Phone"])
        r = answer(self.user, "leave out the transit pass and gym", today=TODAY, history=self.history)
        p = r["charts"][0]["plan"]
        self.assertEqual([b["label"] for b in p["home"]["bills"]], ["Phone"])
        self.assertEqual([b["label"] for b in p["home"]["left_out_by_you"]], ["Transit pass"])
        self.assertEqual(p["home"]["not_found"], ["gym"])
        self.assertIn("your Planner isn't changed", r["reply"])
        self.pass_.refresh_from_db()
        self.assertTrue(self.pass_.is_active)                 # the real Planner item is untouched

    def test_short_fund_says_what_it_covers(self, _fetch):
        from financial_planner.models import EmergencyFund
        EmergencyFund.objects.create(user=self.user, target_amount=Decimal("5000"), current_balance=Decimal("1500"))
        p = plan(self.user, "vancouver", date(2027, 3, 3), date(2027, 3, 24), today=TODAY)   # costs $4,477
        at_leave = Decimal(p["funding"]["at_leave"])                          # $1,500 + deposits before Mar 3
        self.assertEqual(Decimal(p["funding"]["short"]), Decimal("4477.00") - at_leave)
        fits = int((at_leave / Decimal("1.1") - 500) / 170)
        self.assertEqual(p["funding"]["fits_days"], fits)
        self.assertTrue(any(f"covers about {fits} days" in t for t in p["suggestions"]))
        none = plan(self.user, "vancouver", date(2027, 3, 3), None, today=TODAY)
        self.assertEqual(none["suggested_days"]["days"], 7)                  # at least a week

    def test_unclear_follow_ups_go_to_the_ai(self, _fetch):
        self.assertIsNone(answer(self.user, "no no. Only for the vacation plan, not in the real planner",
                                 today=TODAY, history=self.history))


@mock.patch("financial_planner.fx._fetch")
class ConversationAndUnpaidTests(TestCase):
    def setUp(self):
        from financial_planner.models import EmergencyFund
        self.user = get_user_model().objects.create_user(email="up@example.test", username="up", password="x-Test-12345")
        RecurringItem.objects.create(user=self.user, label="Pay", amount=Decimal("1400"), due_day=15, category="income",
                                     frequency="biweekly", anchor_date=date(2026, 12, 18))
        RecurringItem.objects.create(user=self.user, label="Rent", amount=Decimal("1500"), due_day=1, category="fixed_expense")
        EmergencyFund.objects.create(user=self.user, target_amount=Decimal("5000"), current_balance=Decimal("4000"))
        ExchangeRate.objects.create(code="INR", per_cad=Decimal("61.5"))

    def test_a_date_answer_continues_the_trip_and_is_never_an_expense(self, _fetch):
        from expenses.models import Expense
        first = "how many days can i afford to go for a vacation to india. note that my vacation is not paid"
        r = answer(self.user, first, today=TODAY)
        self.assertIn("Which dates", r["reply"])
        history = [{"role": "user", "content": first}, {"role": "assistant", "content": r["reply"]}]
        r = answer(self.user, "july 29", today=TODAY, history=history)
        self.assertEqual(r["intent"], "vacation")
        p = r["charts"][0]["plan"]
        self.assertEqual(p["start"], "2027-07-29")
        self.assertTrue(p["pay"]["unpaid"])
        self.assertIn("suggested_days", p)
        self.assertFalse(Expense.objects.filter(user=self.user).exists())
        self.assertIsNone(answer(self.user, "july 29", today=TODAY))          # no trip: a date alone does nothing

    def test_unpaid_time_off_cuts_the_paycheques(self, _fetch):
        paid = plan(self.user, "India", date(2027, 3, 3), date(2027, 3, 31), today=TODAY)
        unpaid = plan(self.user, "India", date(2027, 3, 3), date(2027, 3, 31), today=TODAY, unpaid=True)
        self.assertEqual(paid["pay"]["lost"], "0.00")
        self.assertGreater(Decimal(unpaid["pay"]["lost"]), 0)
        got = lambda p: Decimal(p["home"]["pay_total"]) + Decimal(p["back"]["pay_total"])
        self.assertEqual(got(paid) - got(unpaid), Decimal(unpaid["pay"]["lost"]))
        self.assertGreaterEqual(Decimal(unpaid["ready_total"]), Decimal(paid["ready_total"]))
        from financial_planner.vacation import afford_days
        self.assertEqual(afford_days(Decimal("1100"), Decimal("0"), Decimal("50"), Decimal("45")), 11)  # 1100 / (55 + 45)


@mock.patch("financial_planner.fx._fetch")
class FundDepositsTests(TestCase):
    def test_deposits_into_the_fund_accounts_are_not_bills(self, _fetch):
        from financial_planner.models import EmergencyFund, Investment
        user = get_user_model().objects.create_user(email="fd@example.test", username="fd", password="x-Test-12345")
        RecurringItem.objects.create(user=user, label="Phone", amount=Decimal("60"), due_day=20, category="fixed_expense")
        item = RecurringItem.objects.create(user=user, label="CIBC Savings", amount=Decimal("100"), due_day=10,
                                            category="fixed_expense")
        Investment.objects.create(user=user, kind="rd", name="CIBC Savings", currency="CAD", start_date=date(2026, 1, 10),
                                  payment=Decimal("100"), payment_frequency="monthly", rate=Decimal("0"),
                                  in_emergency_fund=True, recurring_item=item)
        EmergencyFund.objects.create(user=user, target_amount=Decimal("5000"))
        p = plan(user, "vancouver", date(2027, 3, 3), date(2027, 3, 24), today=TODAY)
        self.assertEqual([b["label"] for b in p["home"]["bills"]], ["Phone"])
        self.assertEqual([b["label"] for b in p["home"]["to_fund"]], ["CIBC Savings"])
        self.assertEqual(p["home"]["short"], "160.00")          # no pay: the phone and the deposit both leave chequing
        self.assertTrue(any("Pausing those deposits" in t for t in p["suggestions"]))


@mock.patch("financial_planner.fx._fetch")
class RememberUnpaidTests(TestCase):
    def setUp(self):
        ExchangeRate.objects.create(code="INR", per_cad=Decimal("61.5"))

    def test_saying_it_once_applies_to_every_trip(self, _fetch):
        from .models import Memory
        user = get_user_model().objects.create_user(email="ru@example.test", username="ru", password="x-Test-12345")
        RecurringItem.objects.create(user=user, label="Pay", amount=Decimal("1400"), due_day=15, category="income",
                                     frequency="biweekly", anchor_date=date(2026, 12, 18))
        r = answer(user, "my vacation is not paid", today=TODAY)
        self.assertIn("unpaid time off", r["reply"])
        self.assertTrue(Memory.objects.filter(user=user, text="My vacation time off is unpaid.").exists())
        r = answer(user, "plan my vacation to India from Mar 3 to Mar 24", today=TODAY)
        self.assertTrue(r["charts"][0]["plan"]["pay"]["unpaid"])
        from .tools import plan_vacation
        self.assertTrue(plan_vacation(user, "India", "2027-03-03", "2027-03-24")["pay"]["unpaid"])
        answer(user, "my vacation is paid", today=TODAY)
        self.assertEqual(Memory.objects.filter(user=user).count(), 1)
        r = answer(user, "plan my vacation to India from Mar 3 to Mar 24", today=TODAY)
        self.assertFalse(r["charts"][0]["plan"]["pay"]["unpaid"])

    def test_said_after_a_plan_redoes_it_unpaid(self, _fetch):
        user = get_user_model().objects.create_user(email="ru2@example.test", username="ru2", password="x-Test-12345")
        RecurringItem.objects.create(user=user, label="Pay", amount=Decimal("1400"), due_day=15, category="income",
                                     frequency="biweekly", anchor_date=date(2026, 12, 18))
        history = [{"role": "user", "content": "plan my vacation to India from Mar 3 to Mar 24"},
                   {"role": "assistant", "content": "…"}]
        r = answer(user, "my vacation is not paid", today=TODAY, history=history)
        self.assertTrue(r["charts"][0]["plan"]["pay"]["unpaid"])
        self.assertGreater(Decimal(r["charts"][0]["plan"]["pay"]["lost"]), 0)


@mock.patch("financial_planner.fx._fetch")
class PlanEditTests(TestCase):
    """Aurora edits her own plan (card payments at minimum, a bill's amount, added costs,
    paused fund deposits); the Planner and debts never change."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(email="ed@example.test", username="ed", password="x-Test-12345")
        RecurringItem.objects.create(user=self.user, label="Pay", amount=Decimal("4000"), due_day=15, category="income")
        self.phone = RecurringItem.objects.create(user=self.user, label="Phone", amount=Decimal("60"), due_day=20,
                                                  category="fixed_expense")
        Debt.objects.create(user=self.user, name="Visa", debt_type="credit_card", current_balance=Decimal("3000"),
                            credit_limit=Decimal("5000"), annual_interest_rate=Decimal("20"),
                            minimum_payment=Decimal("75"), due_day=22)
        from financial_planner.models import Investment
        item = RecurringItem.objects.create(user=self.user, label="CIBC Savings", amount=Decimal("100"), due_day=16,
                                            category="fixed_expense")
        Investment.objects.create(user=self.user, kind="rd", name="CIBC Savings", currency="CAD", start_date=date(2026, 1, 16),
                                  payment=Decimal("100"), payment_frequency="monthly", rate=Decimal("0"),
                                  in_emergency_fund=True, recurring_item=item)

    def test_edits_change_the_plan_only(self, _fetch):
        base = plan(self.user, "vancouver", date(2027, 3, 3), date(2027, 3, 24), today=TODAY)
        card = next(b for b in base["home"]["bills"] if "Visa" in b["label"])           # the Planner pays $75
        p = plan(self.user, "vancouver", date(2027, 3, 3), date(2027, 3, 24), today=TODAY,
                 changes=[{"name": "credit cards", "amount": 50}, {"name": "phone", "amount": 40},
                          {"name": "gym", "amount": 10}],
                 extra_costs=[{"label": "Gifts", "amount": 300}], skip=["fund deposits"])
        bills = {b["label"]: b for b in p["home"]["bills"]}
        self.assertEqual((bills[card["label"]]["amount"], bills[card["label"]]["was"]), ("50.00", "75.00"))
        self.assertEqual((bills["Phone"]["amount"], bills["Phone"]["was"]), ("40.00", "60.00"))
        self.assertEqual(Decimal(p["trip_total"]), Decimal(base["trip_total"]) + 300)
        self.assertEqual(p["home"]["to_fund"], [])
        self.assertIn("CIBC Savings", [b["label"] for b in p["home"]["left_out_by_you"]])
        self.assertEqual(p["home"]["not_found"], ["gym"])
        from financial_planner import vacation as trip
        s = trip.summary(p)
        self.assertIn("Changed in this plan only", s)
        self.assertIn("Gifts", s)
        self.phone.refresh_from_db()
        self.assertEqual(self.phone.amount, Decimal("60"))                   # the Planner is untouched
        self.assertEqual(Debt.objects.get(user=self.user).minimum_payment, Decimal("75"))
        # "minimum" uses the debt's minimum payment (never more than the Planner pays).
        m = plan(self.user, "vancouver", date(2027, 3, 3), date(2027, 3, 24), today=TODAY,
                 changes=[{"name": "visa", "amount": "minimum"}])
        self.assertEqual(next(b for b in m["home"]["bills"] if "Visa" in b["label"])["amount"], "75.00")

    def test_the_ai_tool_takes_edits(self, _fetch):
        from .tools import plan_vacation
        r = plan_vacation(self.user, "vancouver", "2027-03-03", "2027-03-24",
                          change_bills=[{"name": "phone", "amount": 40}], extra_costs=[{"label": "Visa fee", "amount": 100}])
        self.assertTrue(r["ok"])
        self.assertIn("Visa fee", [c["label"] for c in r["chart"]["data"]])

    def test_after_an_ai_edit_follow_ups_go_to_the_ai(self, _fetch):
        history = [{"role": "user", "content": "plan my vacation to vancouver from Mar 3 to Mar 24"},
                   {"role": "assistant", "content": "…"},
                   {"role": "user", "content": "make the card payments minimum, trip plan only"},
                   {"role": "assistant", "content": "…"}]
        self.assertIsNone(answer(self.user, "ticket is $450", today=TODAY, history=history))


@mock.patch("financial_planner.fx._fetch")
class AwayIncomeAndWhatIfTests(TestCase):
    """Tips stop while you're away; the cash flow can try a what-if without changing anything."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(email="ti@example.test", username="ti", password="x-Test-12345")
        RecurringItem.objects.create(user=self.user, label="Salary", amount=Decimal("1400"), due_day=15, category="income")
        self.tips = RecurringItem.objects.create(user=self.user, label="Tips", amount=Decimal("150"), due_day=8,
                                                 category="income")
        RecurringItem.objects.create(user=self.user, label="Phone", amount=Decimal("60"), due_day=20, category="fixed_expense")

    def test_tips_are_not_counted_while_away(self, _fetch):
        p = plan(self.user, "vancouver", date(2027, 3, 3), date(2027, 3, 24), today=TODAY)
        self.assertEqual([r["label"] for r in p["home"]["paycheques"]], ["Salary"])
        self.assertEqual([r["label"] for r in p["home"]["no_income"]], ["Tips"])
        from financial_planner import vacation as trip
        self.assertIn("since you won't be working", trip.summary(p))

    def test_cash_flow_what_if(self, _fetch):
        from .tools import get_cash_flow
        base = get_cash_flow(self.user, from_date="2027-03-01", to_date="2027-03-31", balance=1000)
        r = get_cash_flow(self.user, from_date="2027-03-01", to_date="2027-03-31", balance=1000,
                          what_if=[{"name": "tips", "from": "2027-03-01", "to": "2027-03-31"}])
        self.assertEqual(Decimal(base["end_balance"]) - Decimal(r["end_balance"]), Decimal("150.00"))
        self.assertEqual(r["what_if"][0]["changed"][0]["date"], "2027-03-08")
        self.tips.refresh_from_db()
        self.assertEqual(self.tips.amount, Decimal("150"))               # nothing saved
