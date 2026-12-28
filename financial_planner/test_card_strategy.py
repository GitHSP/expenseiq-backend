from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from .models import Debt, RecurringItem
from .services import get_or_create_current_plan
from .usage_plan import CardStrategy, UsageTarget, month_start


class CardStrategyTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="cs@example.com", email="cs@example.com", password="pw-12345678")
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.hi = Debt.objects.create(user=self.user, name="Store Card", debt_type="credit_card", current_balance=900,
                                      credit_limit=1000, annual_interest_rate="29.99", minimum_payment=25, due_day=10)
        self.lo = Debt.objects.create(user=self.user, name="Visa", debt_type="credit_card", current_balance=950,
                                      credit_limit=1000, annual_interest_rate="19.99", minimum_payment=30, due_day=20)
        RecurringItem.objects.create(user=self.user, label="Pay", amount=3000, category="income", due_day=15)
        self.month = month_start(timezone.localdate())

    def items(self):
        plan, _ = get_or_create_current_plan(self.user)
        return {(i.linked_debt.name, i.category): i.amount for i in plan.checklist_items.filter(linked_debt__isnull=False)}

    def test_avalanche_puts_the_surplus_on_the_highest_rate(self):
        items = self.items()
        self.assertEqual(items[("Store Card", "debt_extra")], Decimal("875.00"))     # the rest of its balance after the minimum
        self.assertNotIn(("Visa", "debt_extra"), items)
        # Visa is at 95%: the surplus first gets it just under 90% (950 - 30 - 21 = 899).
        self.assertEqual(items[("Visa", "debt_min")], Decimal("51.00"))

    def test_avalanche_cards_under_90_only_from_what_is_left(self):
        RecurringItem.objects.filter(user=self.user, label="Pay").update(amount=60)   # 5 left after the minimums
        items = self.items()
        self.assertEqual(items[("Visa", "debt_min")], Decimal("35.00"))               # only the 5 that's left
        self.assertEqual(items.get(("Store Card", "debt_extra"), Decimal("0")), Decimal("0"))   # nothing left for it

    def test_next_month_says_what_extra_gets_each_card_under_90(self):
        from .usage_plan import card_status
        RecurringItem.objects.filter(user=self.user, label="Pay").update(amount=55)   # nothing left over
        Debt.objects.filter(id=self.lo.id).update(current_balance=990)
        self.items()
        nm = card_status(self.user, timezone.localdate())["next_month"]
        rows = {r["name"]: r for r in nm["cards"]}
        total = Decimal("0")
        for name, r in rows.items():
            after, extra = Decimal(r["after_planned_payments"]), Decimal(r["extra_to_get_under_90"])
            self.assertEqual(Decimal(r["start_of_next_month"]) - Decimal(r["planned_next_month"]), after)
            self.assertLess((after - extra) * 100, Decimal("1000") * 90, name)      # under 90% after the extra
            if extra:
                self.assertGreaterEqual((after - extra + 1) * 100, Decimal("1000") * 90 - 100, name)   # and not much more
            total += extra
        self.assertGreater(Decimal(rows["Visa"]["extra_to_get_under_90"]), 0)
        self.assertEqual(Decimal(nm["extra_to_get_all_under_90"]), total)

    def test_usage_mode_pays_each_card_its_planned_amount_in_one_line(self):
        UsageTarget.objects.create(user=self.user, month=self.month, target=90)
        res = self.client.put("/api/fp/usage-plan/", {"strategy": "usage"}, format="json")
        self.assertEqual(res.data["strategy"], "usage")
        items = self.items()
        # 1850 owed of 2000: 50 to come off to be at 90% (1800). Minimums 55 cover it.
        self.assertEqual((items[("Store Card", "debt_min")], items[("Visa", "debt_min")]), (Decimal("25.00"), Decimal("30.00")))
        self.assertFalse(any(cat == "debt_extra" for _, cat in items))

        UsageTarget.objects.filter(user=self.user).update(target=80)
        self.client.put("/api/fp/usage-plan/", {"strategy": "usage"}, format="json")   # re-sync
        from .services import sync_current_month
        sync_current_month(self.user)
        items = self.items()
        # 250 to come off: minimums 55; Visa is at 95%, so 21 more gets it to 899 (under 90%);
        # the other 174 to the 29.99% card.
        self.assertEqual(items[("Store Card", "debt_min")], Decimal("199.00"))
        self.assertEqual(items[("Visa", "debt_min")], Decimal("51.00"))

    def test_no_target_this_month_falls_back_to_avalanche(self):
        # Targets only from next month (so none are filled in): this month is avalanche.
        from .usage_plan import _add_months
        UsageTarget.objects.create(user=self.user, month=_add_months(self.month, 1), target=90)
        self.client.put("/api/fp/usage-plan/", {"strategy": "usage"}, format="json")
        self.assertIn(("Store Card", "debt_extra"), self.items())

    def test_card_plan_shows_the_planners_payments_ticked_or_not(self):
        UsageTarget.objects.create(user=self.user, month=self.month, target=90)
        self.client.put("/api/fp/usage-plan/", {"strategy": "usage"}, format="json")
        plan, _ = get_or_create_current_plan(self.user)
        visa = plan.checklist_items.get(linked_debt=self.lo, category="debt_min")
        self.client.post(f"/api/fp/checklist/{visa.id}/toggle/", format="json")       # paid: the balance comes down
        s = self.client.get("/api/fp/usage-plan/").data
        rows = {r["name"]: r for r in s["planner_payments"]}
        self.assertEqual((rows["Visa"]["paid"], rows["Visa"]["left"]), ("30.00", "0.00"))
        self.assertEqual((rows["Store Card"]["paid"], rows["Store Card"]["left"]), ("0.00", "25.00"))
        self.assertTrue(rows["Visa"]["items"][0]["paid"])
        # 1850 owed less the 55 planned = 1795 of 2000: under 90% with the Planner's payments.
        self.assertTrue(s["on_track_with_planner"])
        self.assertEqual(s["usage_after_planner"], 89.8)

    def test_step_down(self):
        res = self.client.put("/api/fp/usage-plan/", {"step_down": {"start": 40, "step": 5, "months": 4}}, format="json")
        self.assertEqual([p["target"] for p in res.data["plan"]], [40, 35, 30, 30])        # never below 30%
        self.assertEqual(self.client.put("/api/fp/usage-plan/", {"strategy": "snowball"}, format="json").status_code, 400)

    def test_aurora_sets_the_strategy_and_steps(self):
        from assistant.tools import set_card_usage_plan
        r = set_card_usage_plan(self.user, step_down={"start": 90, "step": 5}, strategy="usage")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["strategy"], "usage")
        self.assertEqual([p["target"] for p in r["plan"]][:3], [90, 85, 80])


class StrategyFillsTargetsTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="st@example.test", username="st", password="x-Test-12345")

    def test_choosing_usage_fills_in_the_5_percent_steps(self):
        from .usage_plan import set_strategy
        filled = set_strategy(self.user, "usage", today=date(2026, 12, 3))
        targets = list(UsageTarget.objects.filter(user=self.user).values_list("month", "target"))
        self.assertEqual(targets[:3], [(date(2026, 12, 1), 90), (date(2027, 1, 1), 85), (date(2027, 2, 1), 80)])
        # It runs until the cards are paid off: 90% down to 0% by 5% a month.
        self.assertEqual(len(targets), 19)
        self.assertEqual(targets[-1], (date(2028, 6, 1), 0))
        self.assertTrue(filled)

    def test_existing_targets_are_kept(self):
        from .usage_plan import set_strategy, set_targets
        set_targets(self.user, {"2026-12": 60, "2027-01": 50})
        self.assertIsNone(set_strategy(self.user, "usage", today=date(2026, 12, 3)))
        # Kept, then continued by the plan's own step (10%) until paid off.
        self.assertEqual(list(UsageTarget.objects.filter(user=self.user).values_list("target", flat=True)),
                         [60, 50, 40, 30, 20, 10, 0])

    def test_a_plan_that_stops_in_may_keeps_going(self):
        from .usage_plan import CardStrategy, continue_plan, set_targets
        CardStrategy.objects.create(user=self.user, mode="usage")
        set_targets(self.user, {"2026-12": 90, "2027-01": 85, "2027-02": 80, "2027-03": 75, "2027-04": 70, "2027-05": 65})
        added = continue_plan(self.user, today=date(2026, 12, 3))
        self.assertEqual(added["2027-06"], 60)
        self.assertEqual(added["2028-06"], 0)
        self.assertEqual(continue_plan(self.user, today=date(2026, 12, 3)), {})        # nothing more to add

    def test_avalanche_fills_nothing(self):
        from .usage_plan import set_strategy
        set_strategy(self.user, "avalanche", today=date(2026, 12, 3))
        self.assertFalse(UsageTarget.objects.filter(user=self.user).exists())


class PaidOffCardKeepsItsLimitTests(TestCase):
    def test_a_card_at_zero_still_counts_toward_the_limit(self):
        from .usage_plan import usage_extras
        user = get_user_model().objects.create_user(email="z@example.test", username="z", password="x-Test-12345")
        Debt.objects.create(user=user, name="Big", debt_type="credit_card", current_balance=900, credit_limit=1000,
                            annual_interest_rate="20", minimum_payment=25, due_day=10)
        small = Debt.objects.create(user=user, name="Small", debt_type="credit_card", current_balance=50, credit_limit=1000,
                                    annual_interest_rate="20", minimum_payment=25, due_day=10)
        first = month_start(timezone.localdate())
        UsageTarget.objects.create(user=user, month=first, target=80)
        # Projected: Small paid off. 900 of 2,000 is 45%, under 80%: Big gets just its $25 minimum.
        # (Counting only Big's limit made it 90% and asked for $100.)
        out = usage_extras(user, first.year, first.month, {}, balances={small.id: Decimal("0")})
        self.assertEqual(list(out.values()), [(Decimal("25"), 80)])


class NextMonthFromProjectedBalancesTests(TestCase):
    """Next month's preview starts from the balances after this month's payments."""

    def setUp(self):
        from .usage_plan import set_targets
        self.user = get_user_model().objects.create_user(email="nm@example.test", username="nm", password="x-Test-12345")
        self.store = Debt.objects.create(user=self.user, name="Store Card", debt_type="credit_card", current_balance=900,
                                         credit_limit=1000, annual_interest_rate="24", minimum_payment=25, due_day=10)
        self.visa = Debt.objects.create(user=self.user, name="Visa", debt_type="credit_card", current_balance=950,
                                        credit_limit=1000, annual_interest_rate="12", minimum_payment=30, due_day=20)
        RecurringItem.objects.create(user=self.user, label="Pay", amount=3000, category="income", due_day=15)
        from .usage_plan import CardStrategy
        CardStrategy.objects.create(user=self.user, mode="usage")
        today = timezone.localdate()
        first = month_start(today)
        nxt = date(first.year + (first.month == 12), first.month % 12 + 1, 1)
        set_targets(self.user, {first.strftime("%Y-%m"): 80, nxt.strftime("%Y-%m"): 75})

    def cards(self):
        from .services import preview_next_month
        return {r["label"].split(" payment")[0].replace(" minimum", ""): r["amount"]
                for r in preview_next_month(self.user)["payments"]}

    def test_this_months_payments_arent_asked_for_again(self):
        plan, _ = get_or_create_current_plan(self.user)
        # This month: 1,850 -> 1,600 (80%): 250 off, Visa 51 (95% -> under 90%) + Store 199.
        # Next month starts at 701 + 2% = 715.02 and 899 + 1% = 907.99 -> 1,623.01; 75% is 1,500: 124 off.
        cards = self.cards()
        self.assertEqual(cards["Visa"], Decimal("30.00"))
        self.assertEqual(cards["Store Card"], Decimal("94"))           # 124 - Visa's 30
        # Paid without changing the balance: still counted as paid.
        item = plan.checklist_items.get(linked_debt=self.store)
        from .services import toggle_checklist_item
        toggle_checklist_item(item, adjust=False)
        self.assertEqual(self.cards()["Store Card"], Decimal("94"))


class NextMonthMeetsItsTargetTests(TestCase):
    """90% this month, 85% next: next month's payments bring the projected
    balances under 85% of the limits, with every card at least $50 + interest."""

    def setUp(self):
        from expenses.models import Account, Statement
        from .usage_plan import CardStrategy, set_targets
        self.user = get_user_model().objects.create_user(email="t85@example.test", username="t85", password="x-Test-12345")
        RecurringItem.objects.create(user=self.user, label="Pay", amount=4000, category="income", due_day=15)
        self.cards = []
        for name, bal, limit, apr, stmt in (("Card A", 4700, 5000, 21, 4800), ("Card B", 2900, 3000, 20, 2950),
                                             ("Card C", 1800, 2000, 25, 1850)):
            d = Debt.objects.create(user=self.user, name=name, debt_type="credit_card", current_balance=bal,
                                    credit_limit=limit, annual_interest_rate=apr, minimum_payment=40, due_day=10)
            acct = Account.objects.create(user=self.user, name=name, kind="credit_card", debt=d)
            Statement.objects.create(user=self.user, account=acct, filename=f"{name}.pdf", period_start=date(2026, 10, 15),
                                     period_end=date(2026, 11, 14), new_balance=stmt, minimum_payment=40)
            self.cards.append(d)
        CardStrategy.objects.create(user=self.user, mode="usage")
        first = month_start(timezone.localdate())
        nxt = date(first.year + (first.month == 12), first.month % 12 + 1, 1)
        set_targets(self.user, {first.strftime("%Y-%m"): 90, nxt.strftime("%Y-%m"): 85})

    def test_next_month_gets_to_85(self):
        from .services import preview_next_month, projected_balances
        get_or_create_current_plan(self.user)
        projected = projected_balances(self.user)
        preview = preview_next_month(self.user)
        paid = {}
        for r in preview["payments"]:
            name = r["label"].split(" payment")[0]
            paid[name] = paid.get(name, Decimal("0")) + r["amount"]
        after = sum(projected[c.id] - paid.get(c.name, Decimal("0")) for c in self.cards)
        limits = sum(Decimal(c.credit_limit) for c in self.cards)
        self.assertLessEqual(after, limits * Decimal("0.85"))
        self.assertGreater(after, limits * Decimal("0.84"))            # not much more than needed
        labels = {r["label"].split(" payment")[0]: r["label"] for r in preview["payments"]}
        # The extra goes to the highest rate card (C); the others get $50 + interest below their next statement.
        self.assertIn("under 85%", labels["Card C"])
        usage = preview["card_usage"]
        self.assertEqual(usage["target"], 85)
        self.assertLessEqual(usage["after"], 85)
        self.assertGreater(usage["before"], 85)
        self.assertIn("expected: $50 below next statement", labels["Card A"])


class MaxedOutFirstTests(TestCase):
    """Extra card money goes to cards at 90%+ first (just enough to get them under), then the highest rate."""

    def test_maxed_card_first_then_highest_rate(self):
        from decimal import Decimal as D
        from django.contrib.auth import get_user_model
        from financial_planner.models import Debt
        from financial_planner.usage_plan import split_payments
        u = get_user_model().objects.create_user(email="mx@example.test", username="mx", password="x-Test-12345")
        full = Debt.objects.create(user=u, name="Full", debt_type="credit_card", current_balance=D("950"),
                                   credit_limit=D("1000"), annual_interest_rate=D("10"), minimum_payment=D("10"))
        high = Debt.objects.create(user=u, name="High", debt_type="credit_card", current_balance=D("500"),
                                   credit_limit=D("1000"), annual_interest_rate=D("29"), minimum_payment=D("10"))
        pays = {r["name"]: D(r["pay"]) for r in split_payments([full, high], D("100"))}
        self.assertEqual(pays["Full"], D("51"))        # 10 minimum + 41 -> 899, under 90%
        self.assertEqual(pays["High"], D("49"))        # the rest to the highest rate


class UsageRuleTests(TestCase):
    """The usage plan as a rule: every month works itself out, months set by hand override it."""

    def setUp(self):
        from rest_framework.test import APIClient
        self.user = get_user_model().objects.create_user(email="ur@example.test", username="ur", password="x-Test-12345")
        Debt.objects.create(user=self.user, name="Visa", debt_type="credit_card", current_balance=900,
                            credit_limit=1000, annual_interest_rate="20", minimum_payment=30, due_day=20)
        RecurringItem.objects.create(user=self.user, label="Pay", amount=3000, category="income", due_day=15)
        self.api = APIClient()
        self.api.force_authenticate(self.user)

    def test_each_month_has_every_cards_balance(self):
        from decimal import Decimal
        Debt.objects.create(user=self.user, name="Store", debt_type="credit_card", current_balance=400,
                            credit_limit=500, annual_interest_rate="25", minimum_payment=20, due_day=10)
        res = self.api.put("/api/fp/usage-plan/", {"rule": {"start": 90, "step": 3, "floor": 30}}, format="json")
        months = res.data["months"]
        self.assertTrue(len(months) > 12)                     # the Planner's months and the ones after
        for m in (months[0], months[6], months[-1]):
            self.assertEqual(set(m["cards"]), {"Visa", "Store"})
            self.assertEqual(sum(Decimal(v) for v in m["cards"].values()), Decimal(m["owed_after"]))
            # Each card's payment that month adds up to the month's total (rounded up to the dollar).
            self.assertEqual(set(m["pays"]), {"Visa", "Store"})
            self.assertLess(abs(sum(Decimal(v) for v in m["pays"].values()) - Decimal(m["pay_off"])), 1)

    def test_plan_tab_card_usage_months_follow_the_card_plan(self):
        from .outlook import add_months
        self.assertIsNone(self.api.get("/api/fp/outlook/").data["planner_utilization"])      # avalanche: the estimate
        months = self.api.put("/api/fp/usage-plan/", {"rule": {"start": 90, "step": 3, "floor": 30}},
                              format="json").data["months"]
        pu = self.api.get("/api/fp/outlook/").data["planner_utilization"]
        first_under = next(i for i, m in enumerate(months) if m["usage_after"] < 50)
        self.assertEqual(pu["overall"]["50"]["months"], first_under)
        self.assertEqual(pu["overall"]["50"]["date"], add_months(timezone.localdate(), first_under).isoformat())
        self.assertIn(str(Debt.objects.get(user=self.user, name="Visa").id), pu["cards"])

    def test_saving_a_rule_alone_switches_to_the_usage_plan(self):
        # The Debt plan screen sends only the rule: the cards are then paid by it, not avalanche.
        self.assertEqual(self.api.get("/api/fp/usage-plan/").data["strategy"], "avalanche")
        res = self.api.put("/api/fp/usage-plan/", {"rule": {"start": 90, "step": 3, "floor": 30}}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["strategy"], "usage")
        # Avalanche can still be picked afterwards; the rule stays as a goal.
        res = self.api.put("/api/fp/usage-plan/", {"strategy": "avalanche"}, format="json")
        self.assertEqual((res.data["strategy"], res.data["rule"]["start"]), ("avalanche", 90))

    def test_rule_runs_on_and_replaces_the_old_list(self):
        from .usage_plan import _add_months, target_for
        first = month_start(timezone.localdate())
        # An old list with a cliff later on.
        UsageTarget.objects.create(user=self.user, month=_add_months(first, 6), target=60)
        res = self.api.put("/api/fp/usage-plan/", {"strategy": "usage", "rule": {"start": 90, "step": 3, "floor": 30}},
                           format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["rule"]["step"], 3)
        self.assertEqual(target_for(self.user, _add_months(first, 6)), 72)          # 90 - 6x3, not the old 60
        self.assertEqual(target_for(self.user, _add_months(first, 40)), 30)         # stops at the floor
        plan = res.data["plan"]
        self.assertEqual([p["target"] for p in plan[:3]], [90, 87, 84])
        self.assertEqual(plan[-1]["target"], 30)
        # One month by hand overrides the rule; the others still follow it.
        res = self.api.put("/api/fp/usage-plan/", {"targets": {_add_months(first, 1).strftime("%Y-%m"): 89}}, format="json")
        self.assertEqual([p["target"] for p in res.data["plan"][:3]], [90, 89, 84])
        self.assertTrue(res.data["plan"][1]["by_hand"])
        # Next month's Planner follows the rule.
        from .services import preview_next_month
        self.assertEqual(preview_next_month(self.user)["card_usage"]["target"], 89)
        # Cleared: back to the month-by-month list (carried on from the months set by hand).
        res = self.api.put("/api/fp/usage-plan/", {"rule": None}, format="json")
        self.assertIsNone(res.data["rule"])
        self.assertNotIn("by_hand", res.data["plan"][0])

    def test_bad_rule(self):
        res = self.api.put("/api/fp/usage-plan/", {"rule": {"start": 90, "step": 0}}, format="json")
        self.assertEqual(res.status_code, 400)


class DoubleMinimumsTests(TestCase):
    """Double minimums: every card pays twice its bank minimum, the leftover goes to the
    one debt picked for it, and other debts (an EMI) keep their own payments."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(username="dm@example.com", email="dm@example.com", password="pw-12345678")
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        Debt.objects.create(user=self.user, name="Store Card", debt_type="credit_card", current_balance=900,
                            credit_limit=1000, annual_interest_rate="29.99", minimum_payment=25, due_day=10)
        Debt.objects.create(user=self.user, name="Tiny Card", debt_type="credit_card", current_balance=30,
                            credit_limit=1000, annual_interest_rate="19.99", minimum_payment=20, due_day=20)
        self.loan = Debt.objects.create(user=self.user, name="Study Loan", debt_type="loan", current_balance=9000,
                                        annual_interest_rate="9", minimum_payment=150, due_day=5)
        Debt.objects.create(user=self.user, name="Phone EMI", debt_type="loan", current_balance=400,
                            annual_interest_rate="0", minimum_payment=50, due_day=8)
        Debt.objects.create(user=self.user, name="Car Loan", debt_type="loan", current_balance=5000,
                            annual_interest_rate="6", minimum_payment=200, due_day=9)
        RecurringItem.objects.create(user=self.user, label="Pay", amount=1000, category="income", due_day=15)
        CardStrategy.objects.create(user=self.user, double_base=0)           # the base has its own tests below

    def test_at_least_the_base_on_every_card(self):
        self.client.put("/api/fp/usage-plan/", {"strategy": "double", "double_base": 100}, format="json")
        items = self.items()
        self.assertEqual(items["Store Card"], Decimal("100.00"))                   # 2 x 25 is less than 100
        self.assertEqual(items["Tiny Card"], Decimal("30.00"))                     # never more than it owes
        self.assertEqual(items["Study Loan"], Decimal("620.00"))                   # 50 less left over for the loan
        Debt.objects.filter(name="Store Card").update(minimum_payment=60)
        r = self.client.put("/api/fp/usage-plan/", {"strategy": "double"}, format="json")
        self.assertEqual(r.data["double_base"], "100.00")                          # kept
        self.assertEqual(self.items()["Store Card"], Decimal("120.00"))            # twice the minimum is more
        for bad in (-1, "abc", 9000, "NaN"):
            self.assertEqual(self.client.put("/api/fp/usage-plan/", {"strategy": "double", "double_base": bad}, format="json").status_code, 400)

    def test_the_base_leaves_cards_already_paid_and_the_loan_alone(self):
        from .services import toggle_checklist_item
        self.client.put("/api/fp/usage-plan/", {"strategy": "double"}, format="json")
        plan, _ = get_or_create_current_plan(self.user)
        for item in plan.checklist_items.filter(linked_debt__debt_type="credit_card"):
            toggle_checklist_item(item)
        before = self.items()
        self.client.put("/api/fp/usage-plan/", {"strategy": "double", "double_base": 100}, format="json")
        self.assertEqual(self.items(), before)
        from .services import preview_next_month
        nxt = {r["label"]: r["amount"] for r in preview_next_month(self.user)["payments"]}
        self.assertEqual(nxt["Store Card payment (at least $100 a card)"], Decimal("100.00"))

    def items(self):
        plan, _ = get_or_create_current_plan(self.user)
        out = {}
        for i in plan.checklist_items.filter(linked_debt__isnull=False):
            out[i.linked_debt.name] = out.get(i.linked_debt.name, Decimal("0")) + i.amount
        return out

    def test_double_minimums_and_the_leftover_to_the_loan(self):
        r = self.client.put("/api/fp/usage-plan/", {"strategy": "double"}, format="json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["strategy"], "double")
        self.assertEqual(r.data["leftover_debt"]["name"], "Study Loan")           # highest rate that isn't a card
        items = self.items()
        self.assertEqual(items["Store Card"], Decimal("50.00"))                    # 2 x 25
        self.assertEqual(items["Tiny Card"], Decimal("30.00"))                     # 2 x 20, but it owes 30
        self.assertEqual(items["Phone EMI"], Decimal("50.00"))                     # its own payment
        self.assertEqual(items["Car Loan"], Decimal("200.00"))
        # 1000 - 50 - 30 - 150 - 50 - 200 = 520 left over, all to the loan on top of its 150.
        self.assertEqual(items["Study Loan"], Decimal("670.00"))

    def test_the_debt_plan_shows_the_planners_own_payments(self):
        from .outlook import build_outlook
        from .services import preview_next_month
        self.assertIsNone(build_outlook(self.user)["double"])                      # another plan: as before
        self.client.put("/api/fp/usage-plan/", {"strategy": "double"}, format="json")
        o = self.client.get("/api/fp/outlook/").data
        rows = o["scenarios"]["planner"]["debts"]
        planned = preview_next_month(self.user)["per_debt"]
        for d in Debt.objects.filter(user=self.user):
            self.assertAlmostEqual(rows[str(d.id)]["payment"], float(planned.get(d.id, 0)), places=2, msg=d.name)
        card, loan = Debt.objects.get(name="Store Card"), self.loan
        # Twice 25: the second 25 is the doubling, not extra.
        self.assertEqual(o["double"]["parts"][str(card.id)], {"minimum": 25.0, "doubling": 25.0, "extra": 0.0})
        self.assertEqual((rows[str(card.id)]["minimum"], rows[str(card.id)]["extra"]), (25.0, 0))
        self.assertEqual(rows[str(loan.id)]["minimum"], 150.0)
        self.assertGreater(rows[str(loan.id)]["extra"], 0)
        self.assertEqual(o["double"]["leftover_to"], "Study Loan")
        s = o["scenarios"]["planner"]
        self.assertTrue(s["months"])
        self.assertEqual(s["months"], max(r["months"] for r in rows.values()))
        self.assertAlmostEqual(s["budget"], sum(r["payment"] for r in rows.values()), places=2)

    def test_comparing_plans_matches_each_plan_and_changes_nothing(self):
        from .outlook import build_outlook
        from .services import preview_next_month
        from .usage_plan import get_strategy, trying
        self.client.put("/api/fp/usage-plan/", {"strategy": "double"}, format="json")
        before, targets = self.items(), UsageTarget.objects.count()
        r = self.client.get("/api/fp/compare-plans/").data
        self.assertEqual((get_strategy(self.user), r["current"]), ("double", "double"))
        self.assertEqual((self.items(), UsageTarget.objects.count()), (before, targets))
        rows = {p["id"]: p for p in r["plans"]}
        self.assertEqual(list(rows), ["avalanche", "double"])                      # no card targets set: no usage row
        self.assertEqual([p["id"] for p in r["plans"] if p["current"]], ["double"])
        shown = build_outlook(self.user)["scenarios"]["planner"]                   # the same date as the plan above it
        self.assertEqual((rows["double"]["date"], rows["double"]["interest"]), (shown["date"], shown["interest"]))
        # The same as the Planner's own next month on that plan (both from this month's payments as they stand).
        with trying("avalanche"):
            nxt = sum(preview_next_month(self.user)["per_debt"].values())
        self.assertEqual(get_strategy(self.user), "double")
        self.assertAlmostEqual(rows["avalanche"]["payment"], float(nxt), places=2)
        self.assertLessEqual(rows["avalanche"]["interest"], rows["double"]["interest"])

    def test_comparing_plans_with_targets_picked_debts_and_nothing_owed(self):
        for i in range(1, 4):
            t = timezone.localdate()
            UsageTarget.objects.update_or_create(user=self.user, defaults={"target": 40}, month=date(
                t.year + (t.month + i - 1) // 12, (t.month + i - 1) % 12 + 1, 1))
        r = self.client.get("/api/fp/compare-plans/").data
        self.assertEqual([p["id"] for p in r["plans"]], ["avalanche", "usage", "double"])
        card = Debt.objects.get(name="Store Card")
        one = self.client.get(f"/api/fp/compare-plans/?debts={card.id}").data
        self.assertLess(one["plans"][-1]["payment"], r["plans"][-1]["payment"])
        Debt.objects.filter(user=self.user).update(current_balance=0)
        self.assertEqual(self.client.get("/api/fp/compare-plans/").data["plans"], [])
        self.assertIn(APIClient().get("/api/fp/compare-plans/").status_code, (401, 403))

    def test_reading_once_gives_the_same_months_with_few_lookups(self):
        from contextlib import nullcontext
        from unittest import mock
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from . import double_path
        from .models import HourlyPay, MonthChange, PayWeek
        today = timezone.localdate()
        y, m = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
        pay = RecurringItem.objects.create(user=self.user, label="Side pay", amount=200, category="income",
                                           frequency="biweekly", anchor_date=today)
        HourlyPay.objects.create(user=self.user, recurring_item=pay, net_per_hour=20, source="expected")
        PayWeek.objects.create(user=self.user, recurring_item=pay, week_start=date(y, m, 10), hours=30)
        RecurringItem.objects.create(user=self.user, label="Car", amount=200, category="fixed_expense", due_day=9,
                                     debt=Debt.objects.get(name="Car Loan"))
        UsageTarget.objects.create(user=self.user, month=date(y, m, 1), target=35)
        MonthChange.objects.create(user=self.user, year=y, month=m, kind="cards_minimum")
        self.client.put("/api/fp/usage-plan/", {"strategy": "double", "double_base": 100}, format="json")
        self.items()
        with mock.patch.object(double_path, "reading_once", nullcontext):
            slow = double_path.compare(self.user, today)
            slow_path = double_path.planner_path(self.user, today, 50, 100)
        with CaptureQueriesContext(connection) as q:
            fast = double_path.compare(self.user, today)
        self.assertEqual(fast, slow)
        self.assertEqual(double_path.planner_path(self.user, today, 50, 100), slow_path)
        self.assertLess(len(q), 60)                                                # however many months it takes
        from .once import looking_ahead
        self.assertFalse(looking_ahead())

    def test_what_if_and_picked_debts_on_double_minimums(self):
        self.client.put("/api/fp/usage-plan/", {"strategy": "double"}, format="json")
        o = self.client.get("/api/fp/outlook/?whatif_extra=200&whatif_lump=300").data
        base, w = o["scenarios"]["planner"], o["whatif"]
        self.assertEqual(w["base"], "planner")
        self.assertLessEqual(w["months"], base["months"])
        self.assertLess(w["interest"], base["interest"])
        card = Debt.objects.get(name="Store Card")
        one = self.client.get(f"/api/fp/outlook/?debts={card.id}").data
        self.assertEqual(one["scenarios"]["planner"]["months"], base["debts"][str(card.id)]["months"])
        self.assertEqual(list(one["double"]["parts"]), [str(card.id)])

    def test_double_minimums_that_never_finish(self):
        Debt.objects.filter(name="Store Card").update(current_balance=50000, minimum_payment=10)
        self.client.put("/api/fp/usage-plan/", {"strategy": "double"}, format="json")
        s = self.client.get("/api/fp/outlook/").data["scenarios"]["planner"]
        self.assertIsNone(s["months"])

    def test_aurora_says_where_the_extra_goes_on_double_minimums(self):
        from assistant.quick import debt_free, extra
        self.client.put("/api/fp/usage-plan/", {"strategy": "double"}, format="json")
        text = extra(self.user, "", timezone.localdate())
        self.assertIn("double minimums", text)
        self.assertIn("Study Loan", text)
        self.assertNotIn("Highest rate first", text)
        self.assertIn("double minimums", debt_free(self.user, "", timezone.localdate()))

    def test_pick_another_debt_for_the_leftover(self):
        car = Debt.objects.get(name="Car Loan")
        r = self.client.put("/api/fp/usage-plan/", {"strategy": "double", "leftover_debt": car.id}, format="json")
        self.assertEqual(r.data["leftover_debt"]["name"], "Car Loan")
        items = self.items()
        self.assertEqual(items["Car Loan"], Decimal("720.00"))
        self.assertEqual(items["Study Loan"], Decimal("150.00"))
        card = Debt.objects.get(name="Store Card")
        bad = self.client.put("/api/fp/usage-plan/", {"strategy": "double", "leftover_debt": card.id}, format="json")
        self.assertEqual(bad.status_code, 400)

    def test_cards_already_paid_this_month_count_at_what_was_paid(self):
        # Paid on avalanche first: the Store Card got the surplus. Switching to double
        # minimums mid-month mustn't treat that money as still left over.
        plan, _ = get_or_create_current_plan(self.user)
        from .services import toggle_checklist_item
        for item in plan.checklist_items.filter(linked_debt__debt_type="credit_card"):
            toggle_checklist_item(item)
        paid_cards = sum(i.amount for i in plan.checklist_items.filter(linked_debt__debt_type="credit_card", is_completed=True))
        self.client.put("/api/fp/usage-plan/", {"strategy": "double"}, format="json")
        items = self.items()
        left = Decimal("1000") - paid_cards - Decimal("150") - Decimal("50") - Decimal("200")
        self.assertEqual(items["Study Loan"], Decimal("150.00") + max(left, Decimal("0")))

    def test_with_a_usage_target_only_the_difference_goes_to_the_loan(self):
        # Cards 930 of 2000; a 30% target means 330 has to come off them this month.
        UsageTarget.objects.create(user=self.user, month=month_start(timezone.localdate()), target=30)
        self.client.put("/api/fp/usage-plan/", {"strategy": "double"}, format="json")
        items = self.items()
        self.assertEqual(items["Store Card"], Decimal("50.00"))
        self.assertEqual(items["Tiny Card"], Decimal("30.00"))
        extra = items["Study Loan"] - Decimal("150.00")
        # The card plan's 330 budget less the 80 of double minimums (rounded up by the plan).
        self.assertGreaterEqual(extra, Decimal("250.00"))
        self.assertLessEqual(extra, Decimal("252.00"))

    def test_cards_all_paid_stay_where_they_are_even_over_the_target(self):
        from assistant.picture import _cards
        from assistant.tools import get_card_status
        from .services import toggle_checklist_item
        UsageTarget.objects.create(user=self.user, month=month_start(timezone.localdate()), target=30)
        self.client.put("/api/fp/usage-plan/", {"strategy": "double"}, format="json")
        plan, _ = get_or_create_current_plan(self.user)
        before = get_card_status(self.user)["this_month_end"]
        self.assertEqual((before["still_to_pay"], before["balance_at_month_end"]), ("80.00", "850.00"))
        for item in plan.checklist_items.filter(linked_debt__debt_type="credit_card"):
            toggle_checklist_item(item)
        s = get_card_status(self.user)
        end = s["this_month_end"]
        self.assertEqual((end["paid_this_month"], end["still_to_pay"], end["balance_now"], end["balance_at_month_end"]),
                         ("80.00", "0.00", "850.00", "850.00"))
        self.assertEqual(end["short_of_target_by"], "550")                 # 30% of the 1,000 still open (Tiny Card is paid off): missing, not planned
        self.assertIsNone(end["change_from_last_month"])                   # no statements to compare with
        self.assertEqual((s["months"][0]["pay_off"], s["months"][0]["owed_after"]), ("0", "850.00"))
        self.assertIn("target_note", s)
        self.assertEqual(end["added_on_statements"], [])
        # A statement this month with interest and a purchase says what went on the card.
        from expenses.models import Account, Statement, StatementTransaction
        from .day_views import local_now
        today = local_now(self.user).date()            # the app's day: in the evening UTC is a day ahead
        acc = Account.objects.create(user=self.user, name="Store Visa", kind="credit_card",
                                     debt=Debt.objects.get(name="Store Card"))
        st = Statement.objects.create(user=self.user, account=acc, filename="s.pdf", period_start=today.replace(day=1),
                                      period_end=today, new_balance=Decimal("850.00"))
        for amount, title in (("-20.00", "INTEREST CHARGES"), ("-45.00", "GROCER"), ("50.00", "PAYMENT THANK YOU")):
            StatementTransaction.objects.create(user=self.user, account=acc, statement=st, date=today, title=title,
                                                description=title, amount=Decimal(amount), kind="expense")
        row = get_card_status(self.user)["this_month_end"]["added_on_statements"][0]
        self.assertEqual((row["name"], row["interest"], row["spending_and_fees"]), ("Store Card", "20.00", "45.00"))
        self.assertTrue(all(p["left"] == "0.00" for p in _cards(self.user)["this_month_payments"]))

    def test_double_minimums_cover_the_target_so_no_extra(self):
        UsageTarget.objects.create(user=self.user, month=month_start(timezone.localdate()), target=90)
        self.client.put("/api/fp/usage-plan/", {"strategy": "double"}, format="json")
        self.assertEqual(self.items()["Study Loan"], Decimal("150.00"))
