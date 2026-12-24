from calendar import monthrange
from datetime import date
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from .models import Account, Statement, StatementTransaction
from .year_summary import year_summary


class YearSummaryTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="y@example.test", username="y", password="x-Test-12345")
        self.acc = Account.objects.create(user=self.user, name="Chequing", kind="chequing")
        self.api = APIClient()
        self.api.force_authenticate(self.user)

    def month(self, y, m, pay, bills, last=None, account=None):
        account = account or self.acc
        st = Statement.objects.create(user=self.user, account=account, filename=f"{account.id}{y}{m}.pdf",
                                      period_start=date(y, m, 1), period_end=date(y, m, last or monthrange(y, m)[1]))
        def tx(amount, kind, title, category=""):
            StatementTransaction.objects.create(user=self.user, account=account, statement=st, date=date(y, m, 5), title=title,
                                                description=title.upper(), amount=D(amount), kind=kind, category=category)
        if pay:
            tx(pay, "income", "Payroll deposit", "Salary")
        for name, v in bills.items():
            tx(f"-{v}", "expense", f"{name} shop", name)
        tx("-5", "skipped", "Monthly service fee")
        tx("-300", "transfer", "Transfer to savings")

    def test_totals_match_accounts_and_categories_add_up(self):
        self.month(2025, 11, "1000", {"Food": "900"})
        self.month(2025, 12, "9999", {"Food": "1"}, last=10)                 # incomplete: not compared
        self.month(2026, 11, "1500", {"Food": "400", "Transport": "100"})
        self.month(2026, 12, "1500", {"Food": "300"}, last=20)
        y = year_summary(self.user, today=date(2026, 12, 24))
        self.assertEqual((y["year"], y["years"]), (2026, [2026, 2025]))
        self.assertEqual((y["income"], y["expenses"], y["net"], y["kept_percent"]), ("3000.00", "800.00", "2200.00", 73))
        self.assertEqual([c["name"] for c in y["categories"]], ["Food", "Transport"])
        self.assertEqual(sum(D(c["total"]) for c in y["categories"]), D(y["expenses"]))
        self.assertEqual(y["bank_charges"], "10.00")
        self.assertEqual([m["status"] for m in y["months"]][9:], ["none", "full", "part"])
        self.assertEqual((y["complete_months"], y["average"]["income"]), (1, "1500.00"))     # only November
        self.assertEqual(y["compare"]["months"], ["2026-11"])
        self.assertEqual(y["compare"]["expenses"], {"now": "500.00", "before": "900.00"})
        months = self.api.get("/api/statements/summary/").data["months"]
        self.assertNotIn("categories", months[0])
        for f in ("income", "expenses", "net"):
            self.assertEqual(sum(D(m[f]) for m in months if m["month"][:4] == "2026"), D(y[f]))

    def test_a_gap_in_another_bank_account_shows(self):
        other = Account.objects.create(user=self.user, name="Second", kind="chequing")
        for m in (1, 2, 3):
            self.month(2026, m, "1000", {"Food": "100"})
        for m in (1, 3):
            self.month(2026, m, None, {"Food": "50"}, account=other)
        y = year_summary(self.user, 2026, today=date(2026, 4, 10))
        self.assertEqual([m["status"] for m in y["months"]][:6], ["full", "part", "full", "none", "future", "future"])

    def test_no_statements_uses_what_was_typed_in(self):
        from .models import Expense, Income
        for d, v in ((date(2025, 11, 3), "800"), (date(2026, 11, 3), "900"), (date(2026, 12, 3), "50")):
            Income.objects.create(user=self.user, title="Pay", amount=D(v), category="Salary", date=d)
        Expense.objects.create(user=self.user, title="Shop", amount=D("120"), category="Food", date=date(2026, 11, 8))
        y = year_summary(self.user, today=date(2026, 12, 24))
        self.assertEqual((y["source"], y["income"], y["expenses"], y["net"]), ("typed", "950.00", "120.00", "830.00"))
        self.assertEqual((y["categories"], y["average"]["income"]), ([{"name": "Food", "total": "120.00"}], "900.00"))
        self.assertEqual(y["compare"]["income"], {"now": "900.00", "before": "800.00"})
        self.month(2026, 11, "1500", {"Food": "400"})                    # statements win once there are any
        y = year_summary(self.user, today=date(2026, 12, 24))
        self.assertEqual((y["source"], y["income"]), ("statements", "1500.00"))

    def test_first_balance_makes_an_account_the_statement_takes_over(self):
        from .accounts import match_existing_account
        c = APIClient()
        u = get_user_model().objects.create_user(email="f@example.test", username="f", password="x-Test-12345")
        c.force_authenticate(u)
        self.assertEqual(c.post("/api/statements/accounts/available/", {"balance": "abc"}, format="json").status_code, 400)
        r = c.post("/api/statements/accounts/available/", {"balance": "640.5"}, format="json")
        self.assertEqual((r.status_code, r.data["total_balance"]), (201, "640.50"))
        self.assertEqual(c.post("/api/statements/accounts/available/", {"balance": "1"}, format="json").status_code, 400)
        mine = Account.objects.get(user=u)
        guess = {"institution": "Test Bank", "kind": "chequing", "last4": "1234", "name": "Test Bank Chequing"}
        self.assertEqual(match_existing_account([mine], guess), mine)
        self.assertIsNone(match_existing_account([mine], {**guess, "kind": "credit_card"}))
        self.assertIsNone(match_existing_account([self.acc], guess))
        r = c.post("/api/statements/import/", {"statements": [{
            "filename": "a.pdf", "file_hash": "h1", "period_start": "2026-11-01", "period_end": "2026-11-30",
            "account": {"id": mine.id, "institution": "Test Bank", "last4": "1234"},
            "transactions": [{"date": "2026-11-05", "description": "SHOP", "title": "Shop", "amount": "-5.00", "kind": "skipped"}],
        }]}, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        mine.refresh_from_db()
        self.assertEqual((mine.institution, mine.last4, mine.current_balance), ("Test Bank", "1234", D("640.50")))
        self.assertEqual(match_existing_account([mine], guess), mine)                     # next month's too
        self.assertIsNone(match_existing_account([mine], {**guess, "institution": "Other Bank", "last4": "9999", "name": "Other"}))

    def test_api_is_private_and_takes_bad_input(self):
        self.month(2025, 11, "1000", {"Food": "900"})
        with mock.patch("financial_planner.day_views.local_now", return_value=__import__("datetime").datetime(2026, 12, 24)):
            self.assertEqual(self.api.get("/api/statements/year/?year=abc").data["year"], 2025)
        self.assertEqual(APIClient().get("/api/statements/year/").status_code, 401)
        c = APIClient()
        c.force_authenticate(get_user_model().objects.create_user(email="z@example.test", username="z", password="x-Test-12345"))
        d = c.get("/api/statements/year/").data
        self.assertEqual((d["years"], d["income"], d["average"], d["compare"]), ([], "0.00", None, None))
