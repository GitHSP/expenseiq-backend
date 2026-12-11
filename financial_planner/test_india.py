from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from .india import india_transfers
from .models import Debt, Investment, RecurringItem

RATE = Decimal("62.5")          # rupees for 1 CAD (made-up figures)


class IndiaTransfersTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="in@example.test", username="in", password="x-Test-12345")
        RecurringItem.objects.create(user=self.user, label="Pay", amount=Decimal("2000"), category="income",
                                     frequency="biweekly", anchor_date=date(2026, 1, 2))   # Feb 27, Mar 13, Mar 27, Apr 10
        rd_rec = RecurringItem.objects.create(user=self.user, label="RD", amount=Decimal("160"), due_day=5,
                                              original_amount=Decimal("10000"), original_currency="INR")
        Investment.objects.create(user=self.user, kind="rd", name="Home RD", currency="INR", start_date=date(2025, 1, 5),
                                  payment=Decimal("10000"), rate=Decimal("7"), term_years=5, recurring_item=rd_rec)
        RecurringItem.objects.create(user=self.user, label="Phone back home", amount=Decimal("32"), due_day=10,
                                     original_amount=Decimal("2000"), original_currency="INR")
        RecurringItem.objects.create(user=self.user, label="Netflix", amount=Decimal("20"), due_day=8)   # CAD: not counted
        self.loan = Debt.objects.create(user=self.user, name="Study loan", current_balance=Decimal("9000"), debt_type="loan",
                                        annual_interest_rate=Decimal("9"), minimum_payment=Decimal("480"), due_day=15,
                                        original_currency="INR", original_minimum_payment=Decimal("30000"),
                                        original_current_balance=Decimal("562500"))

    def test_gathers_rupee_payments_and_one_transfer_fits(self):
        out = india_transfers(self.user, date(2026, 2, 20), RATE)
        self.assertEqual(sorted(p["label"] for p in out["payments"]), ["Home RD", "Phone back home", "Study loan"])
        self.assertEqual(out["total_inr"], "42000.00")
        march = out["months"][0]
        self.assertEqual(march["month"], "2026-03")
        self.assertEqual(march["one"]["send_on"], "2026-02-27")        # the payday before the RD is due (Mar 5 - 3 days)
        self.assertEqual(march["one"]["total_cad"], "672.00")
        self.assertEqual(march["recommended"], "one")
        april = out["months"][1]
        self.assertEqual([t["send_on"] for t in april["two"]], ["2026-03-27", "2026-04-10"])   # the loan can wait for Apr 10

    def test_small_side_income_is_not_a_payday(self):
        RecurringItem.objects.create(user=self.user, label="Side gig", amount=Decimal("150"), category="income",
                                     frequency="biweekly", anchor_date=date(2026, 1, 7))       # Mar 4, Mar 18...
        out = india_transfers(self.user, date(2026, 2, 20), RATE)
        sends = {t["send_on"] for mo in out["months"] for k in ("one", "two") for t in
                 ([mo[k]] if isinstance(mo[k], dict) else (mo[k] or []))}
        self.assertTrue(sends)
        self.assertFalse({"2026-03-04", "2026-03-18", "2026-04-01"} & sends)

    def test_marking_a_transfer_sent_shows_it_and_ticks_the_planner(self):
        from rest_framework.test import APIClient
        from .models import ChecklistItem, RupeePaymentSent
        from .services import get_or_create_month_plan
        plan, _ = get_or_create_month_plan(self.user, 2026, 3)
        api = APIClient()
        api.force_authenticate(self.user)
        from unittest import mock
        with mock.patch("financial_planner.day_views.local_now") as now:
            from datetime import datetime
            now.return_value = datetime(2026, 2, 20, 9, 0)
            res = api.post("/api/fp/india-transfers/sent/", {"month": "2026-03", "labels": ["Home RD", "Study loan"],
                                                             "sent_on": "2026-02-27"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(RupeePaymentSent.objects.filter(user=self.user).count(), 2)
        self.assertTrue(plan.checklist_items.get(recurring_item__label="RD").is_completed)
        march = india_transfers(self.user, date(2026, 2, 20), RATE)["months"][0]
        self.assertEqual(sorted(s["label"] for s in march["sent"]), ["Home RD", "Study loan"])
        self.assertEqual([c["label"] for c in march["one"]["covers"]], ["Phone back home"])
        with mock.patch("financial_planner.day_views.local_now") as now:
            now.return_value = datetime(2026, 2, 20, 9, 0)
            api.delete("/api/fp/india-transfers/sent/", {"month": "2026-03", "labels": ["Home RD", "Study loan"]}, format="json")
        self.assertFalse(RupeePaymentSent.objects.filter(user=self.user).exists())
        self.assertFalse(ChecklistItem.objects.get(pk=plan.checklist_items.get(recurring_item__label="RD").pk).is_completed)

    def test_a_big_month_is_split_across_two_paychecks(self):
        self.loan.original_minimum_payment = Decimal("60000")
        self.loan.save()
        april = india_transfers(self.user, date(2026, 2, 20), RATE)["months"][1]
        self.assertEqual(april["recommended"], "two")
        self.assertEqual([t["total_inr"] for t in april["two"]], ["12000.00", "60000.00"])

    def test_no_payday_in_time_means_send_now(self):
        out = india_transfers(self.user, date(2026, 3, 1), RATE)              # RD due Mar 5, next pay Mar 13
        march = out["months"][0]
        self.assertTrue(march["one"]["from_balance"])
        self.assertEqual(march["one"]["send_on"], "2026-03-01")

    def test_this_month_leaves_out_what_was_already_due_and_sends_today_when_tight(self):
        out = india_transfers(self.user, date(2026, 3, 8), RATE)     # RD (5th) already due; phone due 10th
        march = out["months"][0]
        self.assertEqual([c["label"] for c in march["one"]["covers"]], ["Phone back home", "Study loan"])
        self.assertEqual((march["one"]["send_on"], march["one"]["late"]), ("2026-03-08", True))
        self.assertTrue(all(m["one"]["send_on"] for m in out["months"]))

    def test_a_payday_just_before_the_due_date_beats_sending_today(self):
        out = india_transfers(self.user, date(2026, 3, 12), RATE)    # payday Fri Mar 13, loan due Mar 15
        march = out["months"][0]
        self.assertEqual((march["one"]["send_on"], march["one"]["late"], march["one"]["from_balance"]),
                         ("2026-03-13", True, False))

    def test_an_unlinked_rd_is_due_on_its_start_day(self):
        Investment.objects.create(user=self.user, kind="rd", name="Second RD", currency="INR", start_date=date(2025, 6, 11),
                                  payment=Decimal("5000"), rate=Decimal("7"), term_years=5)
        rows = {r["label"]: r for r in india_transfers(self.user, date(2026, 3, 1), RATE)["payments"]}
        self.assertEqual(rows["Second RD"]["due_day"], 11)

    def test_api_uses_the_apps_rate(self):
        c = APIClient()
        c.force_authenticate(self.user)
        r = c.get("/api/fp/india-transfers/?inr_per_cad=62.5")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["total_cad"], "672.00")
