from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from .models import Expense, StatementsOnly, StatementTransaction


class StatementsOnlyTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="s@example.com", email="s@example.com", password="pw-12345678")
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def statement(self, end, rows, name=None):
        """rows: (date, description, amount, kind, import_category or None)"""
        txs = []
        for d, desc, amount, kind, cat in rows:
            t = {"date": d, "description": desc, "title": desc.title(), "amount": amount, "kind": kind}
            if cat:
                t["import"] = {"kind": "expense", "title": desc.title(), "category": cat}
            txs.append(t)
        res = self.client.post("/api/statements/import/", {"statements": [{
            "filename": name or f"visa-{end}.pdf", "file_hash": f"h-{name or end}", "period_start": rows[0][0], "period_end": end,
            "account": {"name": "Chequing", "kind": "chequing", "institution": "CIBC"},
            "transactions": txs}]}, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        return res

    def typed(self, title, amount, day, category="Food & Dining", **extra):
        res = self.client.post("/api/expenses/", {"title": title, "amount": amount, "category": category,
                                                  "date": day, **extra}, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        return Expense.objects.get(id=res.data["id"])

    def test_switch_removes_typed_in_and_uses_the_statement_rows(self):
        self.typed("Groceries", "45.10", "2026-11-03", category="Household")
        self.typed("Cash lunch", "12.00", "2026-11-05")
        self.statement("2026-11-14", [
            ("2026-11-04", "LOBLAWS 123", "-45.10", "duplicate", None),        # skipped: typed in already
            ("2026-11-06", "NETFLIX", "-16.99", "skipped", "Subscriptions"),
        ])
        before = self.client.get("/api/expenses/statements-only/").data
        self.assertEqual((before["typed_in"], before["from_statements"], before["not_on_a_statement"]), (2, 1, 1))
        self.assertFalse(before["on"])

        res = self.client.post("/api/expenses/statements-only/", {"on": True}, format="json")
        self.assertEqual((res.data["removed"], res.data["from_statements"]), (2, 1))
        self.assertTrue(res.data["on"])
        left = {(e.title, e.amount, e.category) for e in Expense.objects.filter(user=self.user)}
        self.assertEqual(left, {("Netflix", Decimal("16.99"), "Subscriptions"),
                                ("Loblaws 123", Decimal("45.10"), "Household")})   # the category the user picked
        tx = StatementTransaction.objects.get(description="LOBLAWS 123")
        self.assertEqual((tx.kind, tx.expense.amount), ("expense", Decimal("45.10")))

    def test_a_copy_from_an_overlapping_statement_isnt_added_twice(self):
        self.typed("Groceries", "45.10", "2026-11-03")
        self.statement("2026-11-14", [("2026-11-04", "LOBLAWS", "-45.10", "duplicate", None)], name="a.pdf")
        self.statement("2026-11-20", [("2026-11-04", "LOBLAWS", "-45.10", "duplicate", None)], name="b.pdf")
        self.client.post("/api/expenses/statements-only/", {"on": True}, format="json")
        self.assertEqual(Expense.objects.filter(user=self.user).count(), 1)

    def test_after_the_switch_typed_in_is_temporary_until_the_statement(self):
        StatementsOnly.objects.create(user=self.user)
        pending = self.typed("Groceries", "30.00", "2026-12-02", category="Household")
        cash = self.typed("Barber", "20.00", "2026-12-02", pending=False)
        self.assertTrue(pending.pending)
        self.assertFalse(cash.pending)
        # The upload preview doesn't call the row "Already recorded" because of a temporary one.
        from .statement_import import build_preview
        rows = build_preview(self.user, [{"rows": [{"date": date(2026, 12, 4), "description": "LOBLAWS",
                                                     "amount": Decimal("-30.00")}], "flip": False}])
        self.assertFalse(rows[0]["duplicate_expense"])
        res = self.statement("2026-12-14", [("2026-12-04", "LOBLAWS", "-30.00", "skipped", "Other")])
        self.assertEqual(res.data["replaced_temporary"], 1)
        left = {(e.title, e.category, e.pending) for e in Expense.objects.filter(user=self.user)}
        self.assertEqual(left, {("Loblaws", "Household", False), ("Barber", "Food & Dining", False)})

    def test_a_different_amount_isnt_replaced(self):
        StatementsOnly.objects.create(user=self.user)
        self.typed("Groceries", "30.00", "2026-12-02")
        res = self.statement("2026-12-14", [("2026-12-03", "LOBLAWS", "-31.00", "skipped", "Other")])
        self.assertEqual(res.data["replaced_temporary"], 0)
        self.assertEqual(Expense.objects.filter(user=self.user, pending=True).count(), 1)

    def test_switching_off_keeps_temporary_ones(self):
        StatementsOnly.objects.create(user=self.user)
        self.typed("Groceries", "30.00", "2026-12-02")
        res = self.client.post("/api/expenses/statements-only/", {"on": False}, format="json")
        self.assertEqual(res.data["kept"], 1)
        self.assertFalse(res.data["on"])
        self.assertFalse(Expense.objects.get(user=self.user).pending)
        self.assertFalse(self.typed("Coffee", "4.00", "2026-12-03").pending)

    def test_aurora_adds_temporary_unless_not_on_a_statement(self):
        from assistant.tools import add_expense
        StatementsOnly.objects.create(user=self.user)
        add_expense(self.user, "Groceries", 30)
        add_expense(self.user, "Cash tip", 5, not_on_statement=True)
        self.assertEqual({(e.title, e.pending) for e in Expense.objects.filter(user=self.user)},
                         {("Groceries", True), ("Cash tip", False)})
