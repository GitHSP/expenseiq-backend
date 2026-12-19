from datetime import date, datetime, timezone as tz
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from expenses.models import Account
from .forecast import build, find
from .models import Debt, ExchangeRate, HomeAccount, Investment, RecurringItem

TODAY = date(2026, 12, 19)


@mock.patch("financial_planner.fx._fetch")
class ForecastTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="fc@example.test", username="fc", password="x-Test-12345")
        ExchangeRate.objects.create(code="INR", per_cad=D("62.5"))
        Account.objects.create(user=self.user, name="Chequing", kind="chequing", current_balance=D("1000"),
                               balance_updated_at=datetime(2026, 12, 19, 9, tzinfo=tz.utc))
        RecurringItem.objects.create(user=self.user, label="Salary", amount=D("3000"), due_day=15, category="income")
        RecurringItem.objects.create(user=self.user, label="Rent", amount=D("1200"), due_day=1, category="fixed_expense")
        # A rupee bill: ₹6,250 = $100 a month, paid through the India account.
        RecurringItem.objects.create(user=self.user, label="Home loan EMI", amount=D("100"), original_amount=D("6250"),
                                     original_currency="INR", due_day=5, category="fixed_expense",
                                     ends_on=date(2027, 6, 30))
        Debt.objects.create(user=self.user, name="Card", debt_type="credit_card", current_balance=D("900"),
                            credit_limit=D("3000"), annual_interest_rate=D("0"), minimum_payment=D("50"), due_day=20)

    def test_months_and_years(self, _fetch):
        r = build(self.user, TODAY)
        self.assertEqual(len(r["months"]), 12)
        self.assertEqual([y["label"] for y in r["years"]], ["2027", "2028", "2029", "2030", "2031"])
        y27 = find(r, "2027")
        self.assertEqual(y27["income"], "36000.00")
        self.assertEqual(D(y27["to_india"]), D("600.00"))              # Jan-Jun: the EMI ends in June
        self.assertEqual(find(r, "2028")["to_india"], "0.00")
        self.assertEqual(find(r, "2028")["debts_left"], "0.00")
        self.assertTrue(any("Last payment: Home loan EMI" == m["text"] for m in r["milestones"]))
        self.assertTrue(any(m["text"] == "Card paid off" for m in r["milestones"]))
        self.assertIsNone(r["home"])

    def test_india_account_od_and_maturities(self, _fetch):
        HomeAccount.objects.create(user=self.user, balance=D("-10000"), od_limit=D("50000"), od_rate=D("12"),
                                   balance_date=TODAY)
        Investment.objects.create(user=self.user, kind="fd", name="FD home", currency="INR", start_date=date(2026, 3, 1),
                                  payment=D("100000"), rate=D("0"), months=12)
        r = build(self.user, TODAY)
        mar = find(r, "2027-03")["india"]
        self.assertEqual(mar["maturities"], "100000.00")                     # the FD pays into the account
        self.assertEqual(mar["transfers_in"], mar["payments"])               # what the EMI needs is sent
        dec = find(r, "2026-12")["india"]
        self.assertEqual(dec["od_interest"], "100.00")                       # ₹10,000 × 12% / 12
        self.assertTrue(any("FD home pays out" in m["text"] for m in r["milestones"]))
        fd = next(m for m in r["milestones"] if "FD home pays out" in m["text"])
        self.assertEqual(fd["india"], find(r, "2027-03")["india"]["end"])      # what's in the account then
        self.assertEqual(fd["bank"], find(r, "2027-03")["canada_end"])

    def test_od_used_and_picked_deposits(self, _fetch):
        home = HomeAccount.objects.create(user=self.user, name="Home savings", balance=D("5000"), od_used=D("15000"),
                                          od_limit=D("50000"), od_rate=D("12"), balance_date=TODAY)
        fd = Investment.objects.create(user=self.user, kind="fd", name="FD home", currency="INR", start_date=date(2026, 3, 1),
                                       payment=D("100000"), rate=D("0"), months=12)
        other = Investment.objects.create(user=self.user, kind="fd", name="FD other bank", currency="INR",
                                          start_date=date(2026, 3, 1), payment=D("40000"), rate=D("0"), months=12)
        r = build(self.user, TODAY)
        self.assertEqual(find(r, "2026-12")["india"]["start"], "-10000.00")      # 5,000 in it, 15,000 of the OD used
        self.assertEqual(find(r, "2026-12")["india"]["od_interest"], "100.00")
        self.assertEqual(find(r, "2027-03")["india"]["maturities"], "140000.00")  # none picked: every rupee one
        self.assertEqual({d["name"]: d["type"] for d in r["home"]["deposits"]}, {"FD home": "FD", "FD other bank": "FD"})
        api = APIClient()
        api.force_authenticate(self.user)
        r = api.put("/api/fp/home-account/", {"investments": [fd.id]}, format="json").data
        self.assertEqual(find(r, "2027-03")["india"]["maturities"], "100000.00")  # only the picked one
        self.assertEqual(r["home"]["investments"], [fd.id])
        self.assertTrue(any("into Home savings" in m["text"] for m in r["milestones"] if "FD home" in m["text"]))
        self.assertFalse(any("into" in m["text"] for m in r["milestones"] if "FD other" in m["text"]))
        self.assertEqual(r["home"]["net"], "-10000.00")
        r = api.put("/api/fp/home-account/", {"account_type": "nre", "min_balance": "15000"}, format="json").data
        self.assertEqual((r["home"]["account_type"], r["home"]["min_balance"]), ("nre", "15000.00"))
        self.assertTrue(find(r, "2026-12")["india"]["below_min"])
        self.assertTrue(any(m["kind"] == "warn" and "minimum balance" in m["text"] for m in r["milestones"]))
        r = api.put("/api/fp/home-account/", {"investments": []}, format="json").data
        self.assertEqual(find(r, "2027-03")["india"]["maturities"], "0.00")      # none ticked: none
        self.assertFalse(any(d["linked"] for d in r["home"]["deposits"]))
        self.assertIsNotNone(other)
        # The OD is against the other FD: its payout comes in even though it isn't ticked, and the OD closes then.
        r = api.put("/api/fp/home-account/", {"od_against": other.id}, format="json").data
        self.assertEqual(r["home"]["od_ends"], "2027-03-01")
        self.assertEqual(find(r, "2027-03")["india"]["maturities"], "40000.00")
        self.assertTrue(any("OD on FD other bank closes" in m["text"] for m in r["milestones"]))

    def test_fixed_transfer(self, _fetch):
        HomeAccount.objects.create(user=self.user, balance=D("0"), transfer_mode="fixed", monthly_transfer=D("12500"))
        r = build(self.user, TODAY)
        jan = find(r, "2027-01")
        self.assertEqual(jan["india"]["transfers_in"], "12500.00")
        self.assertEqual(jan["india"]["payments"], "6250.00")
        self.assertEqual(jan["to_india"], "200.00")                          # $200 sent instead of the $100 bill

    def test_api_and_aurora(self, _fetch):
        api = APIClient()
        api.force_authenticate(self.user)
        r = api.put("/api/fp/home-account/", {"balance": "25000", "od_limit": "100000", "od_rate": "10.5"}, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["home"]["od_limit"], "100000.00")
        self.assertEqual(api.put("/api/fp/home-account/", {"od_limit": "-5"}, format="json").status_code, 400)
        self.assertEqual(api.get("/api/fp/forecast/").status_code, 200)
        from assistant.tools import TOOL_HANDLERS
        self.assertTrue(TOOL_HANDLERS["get_forecast"](self.user, when="2028")["ok"])
        self.assertFalse(TOOL_HANDLERS["get_forecast"](self.user, when="2040")["ok"])
        api.delete("/api/fp/home-account/")
        self.assertFalse(HomeAccount.objects.exists())

