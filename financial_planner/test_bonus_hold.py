"""A bonus paycheque never leaves the bank short before the next payday."""
from datetime import date
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from expenses.models import Account

from .cashflow import build_cashflow
from .investments import fund_forecast
from .models import Debt, EmergencyFund, RecurringItem
from .schedule import payments
from .usage_plan import CardStrategy

TODAY = date(2027, 3, 20)


class BonusHoldTests(TestCase):
    """Paid every 2 weeks: Apr 2, 16, 30, then May 14. Rent on the 1st and bills on the
    10th come out before May 14, so the Apr 30 pay has to cover them."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(email="bh@example.test", username="bh", password="x-Test-12345")
        RecurringItem.objects.create(user=self.user, label="Pay", amount=D("1400"), category="income",
                                     frequency="biweekly", anchor_date=date(2027, 4, 2))
        self.rent = RecurringItem.objects.create(user=self.user, label="Rent", amount=D("1500"),
                                                 category="fixed_expense", due_day=1)
        RecurringItem.objects.create(user=self.user, label="Bills", amount=D("1100"), category="fixed_expense", due_day=10)
        self.fund = EmergencyFund.objects.create(user=self.user, target_amount=D("6000"), current_balance=D("1000"),
                                                 monthly_contribution=0)
        self.bank = Account.objects.create(user=self.user, name="Sample Chequing", kind="chequing",
                                           current_balance=D("1700"),
                                           balance_updated_at=timezone.make_aware(timezone.datetime(2027, 3, 20, 12)))

    def bonus(self, end=date(2027, 6, 30), day=date(2027, 4, 30)):
        out = []
        rows = payments(self.user, end, TODAY, undated="careful", bonuses=out)
        moved = next((-e["amount"] for e in rows if e["key"][0] == "bonus_pay" and e["date"] == day), D("0"))
        return moved, next(b for b in out if b["date"] == day.isoformat())

    def lowest(self, start=None):
        return D(build_cashflow(self.user, today=TODAY, start=start, end=date(2027, 6, 30))["lowest"])

    def test_keeps_enough_for_the_bills_before_the_next_payday(self):
        # 1,700 − 1,500 + 1,400 − 1,100 + 1,400 = 1,900 on Apr 29; + 1,400 = 3,300 on Apr 30;
        # − 1,500 − 1,100 = 700 on May 10. April has 1,600 left, so the whole 1,400 looked free;
        # only 600 can go, leaving 100.
        moved, b = self.bonus()
        self.assertEqual(moved, D("600.00"))
        self.assertEqual((D(b["kept"]), D(b["held_for_bills"]), b["next_payday"]), (D("800"), D("800"), "2027-05-14"))
        self.assertEqual(self.lowest(), D("100"))

    def test_plenty_in_the_bank_moves_all_of_it(self):
        Account.objects.filter(pk=self.bank.pk).update(current_balance=D("4000"))
        moved, b = self.bonus()
        self.assertEqual((moved, D(b["held_for_bills"])), (D("1400.00"), D("0")))

    def test_the_users_limit_still_counts(self):
        EmergencyFund.objects.update(bonus_limit=D("500"))
        moved, b = self.bonus()
        self.assertEqual((moved, D(b["held_for_bills"])), (D("500.00"), D("0")))
        EmergencyFund.objects.update(bonus_limit=D("1000"))
        self.assertEqual(self.bonus()[0], D("600.00"))

    def test_no_known_balance_holds_nothing(self):
        self.bank.delete()
        self.assertEqual(self.bonus()[0], D("1400.00"))

    def test_nothing_to_spare_moves_nothing(self):
        Account.objects.filter(pk=self.bank.pk).update(current_balance=D("1000"))
        self.assertEqual(self.bonus()[0], D("0"))

    def test_a_full_fund_doesnt_send_it_to_the_loan_either(self):
        EmergencyFund.objects.update(current_balance=D("6000"))
        loan = Debt.objects.create(user=self.user, name="Study Loan", debt_type="loan", current_balance=D("9000"),
                                   annual_interest_rate=D("6"), minimum_payment=D("0"), due_day=30)
        CardStrategy.objects.create(user=self.user, mode="double", leftover_debt=loan)
        rows = payments(self.user, date(2027, 5, 13), TODAY, undated="careful")
        extra = sum(-e["amount"] for e in rows if e["key"][0] == "debt_extra" and e["date"].month == 4)
        # March's and April's own 200 left over go to the loan as always, which leaves 300 at
        # the low point: only 200 of the bonus can go too.
        self.assertEqual(extra, D("400.00"))
        self.assertEqual(self.lowest(date(2027, 4, 30)), D("100"))

    def test_the_fund_forecast_says_what_happens_next(self):
        f = fund_forecast(self.user, today=TODAY)
        nxt = (f or {}).get("next_bonus") or self.bonus()[1]
        self.assertEqual((nxt["date"], D(nxt["to_fund"])), ("2027-04-30", D("600")))

    def test_every_month_ahead_reads_the_balance_once(self):
        from . import bonus_hold
        with mock.patch.object(bonus_hold, "_walk", wraps=bonus_hold._walk) as walk:
            payments(self.user, date(2029, 3, 1), TODAY, undated="careful")
        self.assertEqual(walk.call_count, 1)
        with mock.patch.object(bonus_hold, "_walk", wraps=bonus_hold._walk) as walk:
            payments(self.user, date(2027, 3, 31), TODAY, undated="careful")
        self.assertEqual(walk.call_count, 0)                      # no bonus in range: nothing extra to work out

    def test_the_month_checklist_and_ticking_it(self):
        from .models import ChecklistItem
        from .services import get_or_create_month_plan, sync_month_checklist
        now = date(2027, 4, 30)
        Account.objects.filter(pk=self.bank.pk).update(
            current_balance=D("1900"), balance_updated_at=timezone.make_aware(timezone.datetime(2027, 4, 29, 12)))
        with mock.patch("django.utils.timezone.localdate", return_value=now):
            plan, _ = get_or_create_month_plan(self.user, 2027, 4)
            item = plan.checklist_items.get(label__startswith="Emergency fund — bonus")
            self.assertEqual(item.amount, D("600.00"))
            self.assertIn("$800 kept for bills before May 14", item.label)
            ChecklistItem.objects.filter(pk=item.pk).update(is_completed=True, completed_at=timezone.now())
            sync_month_checklist(plan)
            rows = plan.checklist_items.filter(label__startswith="Emergency fund — bonus")
            self.assertEqual([(r.amount, r.is_completed) for r in rows], [(D("600.00"), True)])
