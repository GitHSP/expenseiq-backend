from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase

from financial_planner.models import Debt, RecurringItem

from . import debt_plan
from .tools import make_debt_plan


class DebtPlanTests(TestCase):
    """A plan in the user's own order: minimums everywhere, the extra to the chosen debt
    from the start month, and finished debts' payments rolling into it."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(email="dp@example.test", username="dp", password="x-Test-12345")
        self.today = date(2026, 3, 10)
        Debt.objects.create(user=self.user, name="Study Loan", debt_type="loan", current_balance=Decimal("6000"),
                            annual_interest_rate=Decimal("9"), minimum_payment=Decimal("150"), due_day=5)
        Debt.objects.create(user=self.user, name="Phone EMI", debt_type="loan", current_balance=Decimal("300"),
                            annual_interest_rate=Decimal("0"), minimum_payment=Decimal("50"), due_day=10)
        Debt.objects.create(user=self.user, name="Maple Card", current_balance=Decimal("800"), credit_limit=Decimal("1000"),
                            annual_interest_rate=Decimal("20"), minimum_payment=Decimal("40"), due_day=12)
        RecurringItem.objects.create(user=self.user, label="Pay", amount=Decimal("3000"), due_day=1, category="income")

    def build(self, **kw):
        return debt_plan.build(self.user, ["study"], today=self.today, **kw)

    def test_extra_from_a_month_and_the_rollover(self):
        p = self.build(start="2026-06", extra=100)
        self.assertTrue(p["ok"])
        self.assertEqual(p["order"][0], "Study Loan")
        self.assertEqual(p["starts"], "Jun 2026")
        t = p["target"]
        self.assertGreater(t["months_sooner"], 0)
        self.assertLess(t["interest_plan"], t["interest_minimums_only"])
        self.assertGreater(p["interest_saved"], 0)
        # Before the start, both lines are the same; after it the plan is lower.
        rows = {r["label"]: r for r in p["chart"]["data"]}
        self.assertEqual(rows["May 26"]["minimum"], rows["May 26"]["plan"])
        self.assertLess(rows["Jul 26"]["plan"], rows["Jul 26"]["minimum"])
        # The phone EMI ends after the start, so its $50 joins the plan.
        texts = " | ".join(m["text"] for m in p["milestones"])
        self.assertIn("Phone EMI paid off; its $50.00 a month now goes to Study Loan", texts)
        self.assertTrue(p["milestones"][0]["text"].startswith("Plan starts"))
        chosen = [s for s in p["sensitivity"] if s["chosen"]]
        self.assertEqual(chosen[0]["extra"], 100)

    def test_debt_ending_before_the_start_stays_in_the_budget(self):
        p = self.build(start="2027-01", extra=0)
        texts = " | ".join(m["text"] for m in p["milestones"])
        self.assertIn("Phone EMI paid off (before the plan starts", texts)
        # With no extra, the card finishing later still rolls its payment into the loan.
        self.assertIn("Maple Card paid off; its $40.00 a month now goes to Study Loan", texts)
        self.assertGreater(p["target"]["months_sooner"], 0)
        self.assertTrue(any("no extra yet" in n.lower() for n in p["needs"]))
        # The table still shows what each extra amount would do.
        self.assertEqual([s["extra"] for s in p["sensitivity"]], [50, 100, 200, 300])
        self.assertTrue(all(s["months_sooner"] > 0 for s in p["sensitivity"]))

    def test_tool_card_and_unknown_debt(self):
        r = make_debt_plan(self.user, ["Study Loan"], start="2026-06", extra=100)
        self.assertEqual(r["chart"]["kind"], "debt_plan_card")
        self.assertIn("Study Loan", r["summary"])
        self.assertFalse(make_debt_plan(self.user, ["nothing"])["ok"])
