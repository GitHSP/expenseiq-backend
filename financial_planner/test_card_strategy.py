from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from .models import Debt, RecurringItem
from .services import get_or_create_current_plan
from .usage_plan import UsageTarget, month_start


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
        # 250 to come off: minimums 55, the other 195 to the 29.99% card.
        self.assertEqual(items[("Store Card", "debt_min")], Decimal("220.00"))
        self.assertEqual(items[("Visa", "debt_min")], Decimal("30.00"))

    def test_no_target_this_month_falls_back_to_avalanche(self):
        # Targets only from next month (so none are filled in): this month is avalanche.
        from .usage_plan import _add_months
        UsageTarget.objects.create(user=self.user, month=_add_months(self.month, 1), target=90)
        self.client.put("/api/fp/usage-plan/", {"strategy": "usage"}, format="json")
        self.assertIn(("Store Card", "debt_extra"), self.items())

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
        self.assertEqual(len(targets), 12)
        self.assertTrue(filled)

    def test_existing_targets_are_kept(self):
        from .usage_plan import set_strategy, set_targets
        set_targets(self.user, {"2026-12": 60})
        self.assertIsNone(set_strategy(self.user, "usage", today=date(2026, 12, 3)))
        self.assertEqual(list(UsageTarget.objects.filter(user=self.user).values_list("target", flat=True)), [60])

    def test_avalanche_fills_nothing(self):
        from .usage_plan import set_strategy
        set_strategy(self.user, "avalanche", today=date(2026, 12, 3))
        self.assertFalse(UsageTarget.objects.filter(user=self.user).exists())
