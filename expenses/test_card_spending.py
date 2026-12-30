from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from .card_spending import CATEGORY, sync
from .models import Account, Expense, Statement, StatementTransaction


class CardSpendingTests(TestCase):
    """Card purchases aren't expenses; a payment to a card from the bank is."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(username="c@example.com", email="c@example.com",
                                                         password="pw-12345678")
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def statement(self, name, kind, account, start, end, rows, last4=""):
        """rows: (date, description, amount, row kind, import or None)"""
        txs = []
        for d, desc, amount, row_kind, imp in rows:
            t = {"date": d, "description": desc, "title": desc.title(), "amount": amount, "kind": row_kind}
            if imp:
                t["import"] = {"kind": imp[0], "title": desc.title(), "category": imp[1]}
            txs.append(t)
        res = self.client.post("/api/statements/import/", {"statements": [{
            "filename": name, "file_hash": f"h-{name}", "period_start": start, "period_end": end,
            "account": {"name": account, "kind": kind, "institution": "Bank", "last4": last4},
            "transactions": txs}]}, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        return res.data

    def upload_month(self):
        self.statement("visa-nov.pdf", "credit_card", "Bank Visa", "2026-11-01", "2026-11-30", [
            ("2026-11-03", "GROCERY MART", "-80.00", "skipped", ("expense", "Food & Dining")),
            ("2026-11-09", "STREAMFLIX", "-20.00", "skipped", ("expense", "Subscriptions")),
            ("2026-11-12", "GROCERY MART", "-40.00", "skipped", ("expense", "Food & Dining")),
            ("2026-11-15", "PAYMENT THANK YOU", "300.00", "transfer", None),
            ("2026-11-28", "PURCHASE INTEREST", "-12.50", "skipped", None),
        ], last4="4321")
        return self.statement("chq-nov.pdf", "chequing", "Chequing", "2026-11-01", "2026-11-30", [
            ("2026-11-10", "HYDRO BILL", "-60.00", "skipped", ("expense", "Bills & Utilities")),
            ("2026-11-14", "MB-CREDIT CARD/LOC PAY. BANK VISA", "-300.00", "transfer", None),
            ("2026-11-20", "TRANSFER TO SAVINGS", "-100.00", "transfer", None),
        ])

    def test_a_card_paid_as_an_online_bill_is_a_card_payment(self):
        self.statement("chq-nov.pdf", "chequing", "Chequing", "2026-11-01", "2026-11-30", [
            ("2026-11-13", "INTERNET BILL PAY VISA, SOMEBANK", "-50.00", "skipped", ("expense", "Bills & Utilities")),
            ("2026-11-14", "INTERNET BILL PAY MASTERCARD, OTHER", "-30.00", "skipped", ("expense", "Bills & Utilities")),
            ("2026-11-15", "INTERNET BILL PAY HYDRO", "-60.00", "skipped", ("expense", "Bills & Utilities")),
        ])
        got = {e.amount: e.category for e in Expense.objects.filter(user=self.user)}
        self.assertEqual(got, {Decimal("50.00"): CATEGORY, Decimal("30.00"): CATEGORY, Decimal("60.00"): "Bills & Utilities"})
        self.assertEqual(sync(self.user)["refiled"], 0)

    def test_the_cleanup_fixes_rows_imported_before(self):
        from importlib import import_module
        from django.apps import apps
        self.statement("chq-nov.pdf", "chequing", "Chequing", "2026-11-01", "2026-11-30", [
            ("2026-11-13", "INTERNET BILL PAY VISA, SOMEBANK", "-50.00", "skipped", ("expense", "Bills & Utilities")),
            ("2026-11-30", "COFFEE SHOP", "-1.92", "skipped", ("expense", "Food & Dining")),
        ])
        for m in (Expense, StatementTransaction):
            m.objects.filter(user=self.user, category=CATEGORY).update(category="Bills & Utilities")
            m.objects.filter(user=self.user, title="Coffee Shop").update(title="Coffee Shop Statement Nov 1 to Nov 30, 2026")
        with patch("builtins.print"):
            import_module("expenses.migrations.0025_bill_pay_to_cards").forwards(apps, None)
        self.assertEqual(set(Expense.objects.filter(user=self.user).values_list("category", flat=True)), {CATEGORY, "Food & Dining"})
        self.assertTrue(Expense.objects.filter(title="Coffee Shop").exists())

    def test_how_new_rows_are_read(self):
        from .statement_import import TRANSFER_PATTERNS, clean_title
        self.assertTrue(TRANSFER_PATTERNS.search("INTERNET BILL PAY VISA, SOMEBANK"))
        self.assertFalse(TRANSFER_PATTERNS.search("INTERNET BILL PAY HYDRO"))
        self.assertFalse(TRANSFER_PATTERNS.search("BILL PAY VISA DEBIT SHOP"))
        self.assertEqual(clean_title("COFFEE SHOP Statement Nov 1 to Nov 30, 2026"), "Coffee Shop")

    def test_card_purchases_are_not_expenses_and_the_payment_is(self):
        res = self.upload_month()
        self.assertEqual(res["card_payments"], 1)
        expenses = {(e.title, e.amount, e.category) for e in Expense.objects.filter(user=self.user)}
        self.assertEqual(expenses, {("Hydro Bill", Decimal("60.00"), "Bills & Utilities"),
                                    ("Bank Visa payment", Decimal("300.00"), CATEGORY)})
        card_rows = StatementTransaction.objects.filter(account__kind="credit_card").exclude(kind="transfer")
        self.assertEqual({t.kind for t in card_rows}, {"card"})
        self.assertEqual(card_rows.get(description="STREAMFLIX").category, "Subscriptions")
        # Own transfers stay out.
        self.assertEqual(StatementTransaction.objects.get(description="TRANSFER TO SAVINGS").kind, "transfer")

        summary = self.client.get("/api/statements/summary/").data
        self.assertEqual(summary["months"][0]["expenses"], "360.00")
        b = self.client.get("/api/statements/breakdown/", {"month": "2026-11"}).data
        self.assertEqual(b["spent"], "360.00")
        cards = next(s for s in b["sections"] if s["key"] == "cards")
        self.assertTrue(cards["counted"])
        self.assertEqual(cards["groups"][0]["name"], "Bank Visa payment")

        a = self.client.get("/api/statements/cards/", {"months": 3}).data
        self.assertEqual(a["total"], {"purchases": "140.00", "charges": "12.50", "refunds": "0.00", "paid": "300.00"})
        self.assertEqual(a["categories"][0], {"name": "Food & Dining", "total": "120.00"})
        self.assertEqual(a["merchants"][0]["name"], "Grocery Mart")
        self.assertEqual(a["merchants"][0]["count"], 2)
        self.assertEqual(a["cards"][0]["name"], "Bank Visa")

    def test_sync_moves_old_card_expenses_and_is_safe_to_rerun(self):
        visa = Account.objects.create(user=self.user, name="Old Visa", kind="credit_card", last4="9876")
        chq = Account.objects.create(user=self.user, name="Chq", kind="chequing")
        st = Statement.objects.create(user=self.user, account=visa, filename="v.pdf",
                                      period_start="2026-10-01", period_end="2026-10-31")
        st2 = Statement.objects.create(user=self.user, account=chq, filename="c.pdf",
                                       period_start="2026-10-01", period_end="2026-10-31")
        e = Expense.objects.create(user=self.user, title="Cafe", amount=Decimal("9.00"), category="Food & Dining",
                                   date="2026-10-05", notes="Imported from v.pdf")
        StatementTransaction.objects.create(user=self.user, statement=st, account=visa, date="2026-10-05",
                                            description="CAFE", title="Cafe", amount=Decimal("-9.00"),
                                            kind="expense", expense=e)
        StatementTransaction.objects.create(user=self.user, statement=st, account=visa, date="2026-10-20",
                                            description="PAYMENT RECEIVED", title="Payment", amount=Decimal("50.00"),
                                            kind="transfer")
        StatementTransaction.objects.create(user=self.user, statement=st2, account=chq, date="2026-10-19",
                                            description="ONLINE BANKING PAYMENT 9876", title="Payment",
                                            amount=Decimal("-50.00"), kind="transfer")
        # A copy of the same payment from an overlapping statement counts once.
        StatementTransaction.objects.create(user=self.user, statement=st2, account=chq, date="2026-10-19",
                                            description="ONLINE BANKING PAYMENT 9876", title="Payment",
                                            amount=Decimal("-50.00"), kind="transfer")
        # A debit card purchase isn't a card payment.
        StatementTransaction.objects.create(user=self.user, statement=st2, account=chq, date="2026-10-21",
                                            description="VISA DEBIT PURCHASE STORE", title="Store",
                                            amount=Decimal("-50.00"), kind="skipped")

        first = sync(self.user)
        self.assertEqual((first["expenses_removed"], first["payments"]), (1, 1))
        self.assertEqual(list(Expense.objects.filter(user=self.user).values_list("title", "amount")),
                         [("Old Visa payment", Decimal("50.00"))])
        self.assertEqual(StatementTransaction.objects.get(description="CAFE").category, "Food & Dining")
        again = sync(self.user)
        self.assertEqual((again["card_rows"], again["payments"]), (0, 0))
        self.assertEqual(Expense.objects.filter(user=self.user).count(), 1)

    def test_temporary_card_purchase_goes_when_the_card_statement_arrives(self):
        self.client.post("/api/expenses/statements-only/", {"on": True}, format="json")
        res = self.client.post("/api/expenses/", {"title": "Groceries", "amount": "80.00", "category": "Food & Dining",
                                                  "date": "2026-11-02"}, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertTrue(Expense.objects.get(title="Groceries").pending)
        self.statement("visa-nov.pdf", "credit_card", "Bank Visa", "2026-11-01", "2026-11-30", [
            ("2026-11-03", "GROCERY MART", "-80.00", "skipped", None),
        ])
        self.assertFalse(Expense.objects.filter(user=self.user).exists())
        row = StatementTransaction.objects.get(description="GROCERY MART")
        self.assertEqual((row.kind, row.category), ("card", "Food & Dining"))

    def test_marking_a_card_row_as_expense_keeps_it_a_card_purchase(self):
        self.upload_month()
        row = StatementTransaction.objects.get(description="PURCHASE INTEREST")
        res = self.client.patch(f"/api/statements/transactions/{row.id}/", {"kind": "expense", "category": "Other"},
                                format="json")
        self.assertEqual(res.data["kind"], "card")
        self.assertFalse(Expense.objects.filter(title__icontains="interest").exists())
