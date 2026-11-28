from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from expenses.models import Account, Expense, Statement, StatementTransaction
from .insights_more import forecast, habit, interest_fees, subscriptions, trends
from .models import Debt, RecurringItem
from .services import recalculate_avalanche_order

TODAY = date(2026, 11, 10)


class InsightsMoreTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="im@example.test", username="im", password="x-Test-12345")
        self.bank = Account.objects.create(user=self.user, name="Chequing", kind="chequing", overdraft_limit=Decimal("200"))
        self.card = Account.objects.create(user=self.user, name="Visa", kind="credit_card")

    def tx(self, account, when, desc, amount, category=""):
        st, _ = Statement.objects.get_or_create(user=self.user, account=account, filename=f"{account.name}-{when:%Y%m}.pdf",
                                                defaults={"period_start": when.replace(day=1), "period_end": when.replace(day=28)})
        return StatementTransaction.objects.create(user=self.user, statement=st, account=account, date=when,
                                                   description=desc, title=desc.title(), amount=Decimal(amount), category=category)

    def test_forecast_finds_the_low_day(self):
        Account.objects.filter(pk=self.bank.pk).update(current_balance=Decimal("300"))
        from django.utils import timezone
        Account.objects.filter(pk=self.bank.pk).update(balance_updated_at=timezone.now())
        RecurringItem.objects.create(user=self.user, label="Rent", amount=Decimal("600"), due_day=15)
        RecurringItem.objects.create(user=self.user, label="Pay", amount=Decimal("1000"), due_day=20, category="income")
        RecurringItem.objects.create(user=self.user, label="Streaming", amount=Decimal("20"), due_day=12, paid_by_card=True)
        f = forecast(self.user, TODAY)
        self.assertTrue(f["known_start"])
        self.assertEqual(f["lowest"], {"date": "2026-11-15", "balance": "-300.00"})     # rent before pay day
        self.assertTrue(f["past_overdraft"])                                           # -300 is past the $200 overdraft
        self.assertNotIn("Streaming", [e["label"] for e in f["events"]])               # on a card
        self.assertEqual(next(p for p in f["points"] if p["date"] == "2026-11-20")["balance"], "700.00")

    def test_undated_items_are_counted_carefully(self):
        RecurringItem.objects.create(user=self.user, label="Pay", amount=Decimal("900"), category="income")      # no pay day
        RecurringItem.objects.create(user=self.user, label="Phone", amount=Decimal("50"))                         # no due day
        f = forecast(self.user, TODAY)
        when = {}
        for e in f["events"]:
            when.setdefault(e["label"], e["date"])               # the first time each comes up
        self.assertEqual(when["Pay"], "2026-11-30")             # income at the end of the month
        self.assertEqual(when["Phone"], "2026-11-10")           # this month's payment: today
        self.assertEqual(sorted(f["no_date"]), ["Pay", "Phone"])

    def test_interest_and_fees(self):
        self.tx(self.card, date(2026, 10, 3), "PURCHASE INTEREST", "-41.10")
        self.tx(self.card, date(2026, 9, 3), "PURCHASE INTEREST", "-38.00")
        self.tx(self.bank, date(2026, 10, 30), "Monthly Fixed Overdraft Fee", "-5.00")
        self.tx(self.card, date(2026, 10, 9), "INTEREST REVERSAL", "-3.00")                   # not a charge
        self.tx(self.card, date(2026, 10, 9), "TIM HORTONS", "-4.50")
        r = interest_fees(self.user, TODAY)
        oct_ = next(m for m in r["months"] if m["month"] == "2026-10")
        self.assertEqual((oct_["interest"], oct_["fees"]), ("41.10", "5.00"))
        self.assertEqual(r["this_year"], "84.10")
        self.assertEqual(r["by_account"][0], {"account": "Visa", "interest": "79.10", "fees": "0.00", "total": "79.10"})

    def test_subscriptions_with_a_price_rise(self):
        for i, amount in enumerate(("-15.99", "-15.99", "-15.99", "-19.99")):
            self.tx(self.card, date(2026, 7 + i, 5), "NETFLIX.COM", amount)
        for i in range(4):
            self.tx(self.card, date(2026, 7 + i, 8), "LOBLAWS 123", "-80.00")               # groceries: not a subscription
        r = subscriptions(self.user, TODAY)
        self.assertEqual([s["name"].upper()[:7] for s in r["items"]], ["NETFLIX"])
        self.assertEqual((r["items"][0]["amount"], r["items"][0]["went_up_from"]), ("19.99", "15.99"))
        self.assertEqual(r["monthly_total"], "19.99")

    def test_trends_and_habit(self):
        for m in range(5, 11):
            Expense.objects.create(user=self.user, title="Food", amount=Decimal("200"), category="Food & Dining", date=date(2026, m, 10))
            Expense.objects.create(user=self.user, title="Smokes", amount=Decimal("60"), category="Smoke & Vape", date=date(2026, m, 12))
        Expense.objects.create(user=self.user, title="Party", amount=Decimal("300"), category="Food & Dining", date=date(2026, 10, 20))
        t = trends(self.user, date(2026, 10, 31))                                    # no statements: October is the latest
        food = next(c for c in t["categories"] if c["category"] == "Food & Dining")
        self.assertTrue(food["above"])                                                # $500 vs a usual $200
        Debt.objects.create(user=self.user, name="Card", current_balance=Decimal("3000"), annual_interest_rate=Decimal("20"),
                            minimum_payment=Decimal("60"))
        RecurringItem.objects.create(user=self.user, label="Pay", amount=Decimal("1500"), category="income")
        recalculate_avalanche_order(self.user)
        h = habit(self.user, TODAY)
        self.assertEqual((h["last_6_months"], h["per_month"]), ("360.00", "60.00"))
        self.assertGreaterEqual(h["if_on_debt"]["months"], 1)

    def test_endpoint(self):
        c = APIClient()
        c.force_authenticate(self.user)
        r = c.get("/api/fp/insights/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(set(r.data), {"forecast", "interest_fees", "subscriptions", "trends", "habit"})
        self.assertEqual(APIClient().get("/api/fp/insights/").status_code, 401)
