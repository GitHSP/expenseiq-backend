from datetime import date
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from .models import Account, Expense, Statement, StatementTransaction
from .review import analyse


class SuggestTests(TestCase):
    """Review: suggested categories, Accept all, and Aurora's check of every category."""

    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user(email="sg@example.test", username="sg", password="x-Test-12345")
        self.bank = Account.objects.create(user=self.user, name="Chequing", kind="chequing")
        self.st = Statement.objects.create(user=self.user, account=self.bank, filename="jan.pdf",
                                           period_start=date(2026, 1, 1), period_end=date(2026, 1, 31))
        self.api = APIClient()
        self.api.force_authenticate(self.user)

    def row(self, title, amount, day, category="Other"):
        e = Expense.objects.create(user=self.user, title=title, amount=D(amount), category=category,
                                   date=date(2026, 1, day), notes="Imported from jan.pdf")
        StatementTransaction.objects.create(user=self.user, statement=self.st, account=self.bank, date=date(2026, 1, day),
                                            description=title.upper(), title=title, amount=-D(amount), kind="expense",
                                            category=category, expense=e)
        return e

    def groups(self):
        return {g["merchant"]: g for g in analyse(self.user)["to_review"]}

    def test_rules_and_history_suggest(self):
        self.row("Galaxy Cinema", "18.55", 3)
        self.row("Glow Hair Studio", "16.00", 4)
        self.row("NSF Fee", "45.00", 5)
        self.row("Zqx Holdings", "9.00", 6)
        Expense.objects.create(user=self.user, title="Zqx Holdings", amount=D("9"), category="Shopping", date=date(2025, 12, 1))
        g = self.groups()
        self.assertEqual((g["Galaxy Cinema"]["suggested"], g["Galaxy Cinema"]["suggested_by"]), ("Entertainment", "rules"))
        self.assertEqual(g["Glow Hair"]["suggested"], "Personal Care & Beauty")
        self.assertEqual(g["NSF Fee"]["suggested"], "Bills & Utilities")
        self.assertEqual((g["Zqx Holdings"]["suggested"], g["Zqx Holdings"]["suggested_by"]), ("Shopping", "history"))

    def test_accept_all_sorts_them_and_makes_rules(self):
        e = self.row("Galaxy Cinema", "18.55", 3)
        res = self.api.post("/api/statements/review/", {"action": "accept_all", "items": [
            {"merchant": "Galaxy Cinema", "ids": [StatementTransaction.objects.get(expense=e).id],
             "category": "Entertainment"}]},
            format="json")
        self.assertEqual(res.status_code, 200)
        e.refresh_from_db()
        self.assertEqual(e.category, "Entertainment")
        self.assertNotIn("Galaxy Cinema", {g["merchant"] for g in res.data["to_review"]})

    def test_ai_fills_in_the_unknown_ones(self):
        self.row("Qzv8821000", "267.96", 8)
        self.row("Sq *Kiosk", "210.00", 9)
        with mock.patch("expenses.review_suggest.ai_available", return_value=True), \
                mock.patch("expenses.review_suggest._ask", return_value='{"1": "Shopping", "2": "Made Up"}') as ask:
            res = self.api.post("/api/statements/review/", {"action": "suggest"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(ask.call_count, 1)
        g = {x["merchant"]: x for x in res.data["to_review"]}
        sugg = {m: (x["suggested"], x["suggested_by"]) for m, x in g.items()}
        self.assertIn(("Shopping", "ai"), sugg.values())
        self.assertIn((None, None), sugg.values())                # "Made Up" isn't a category: ignored

    def test_check_every_category_and_accept(self):
        from assistant.tools import TOOL_HANDLERS
        e = self.row("Harbor Insurance", "19.93", 10, category="Food & Dining")
        self.row("Loblaws", "60.00", 11, category="Food & Dining")
        with mock.patch("expenses.review_suggest.ai_available", return_value=True), \
                mock.patch("expenses.review_suggest._ask", side_effect=lambda p: '{"%d": "Insurance"}' % (
                    [l.split(". ", 1)[1].split(" |")[0] for l in p.splitlines() if ". " in l and " | now:" in l]
                    .index("Harbor Insurance") + 1)):
            r = TOOL_HANDLERS["check_categories"](self.user)
        self.assertTrue(r["ok"], r)
        self.assertEqual([(m["merchant"], m["current"], m["suggested"]) for m in r["misfiled"]],
                         [("Harbor Insurance", "Food & Dining", "Insurance")])
        e.refresh_from_db()
        self.assertEqual(e.category, "Food & Dining")              # nothing changed until accepted
        out = TOOL_HANDLERS["accept_category_suggestions"](self.user, merchants=["Harbor Insurance"])
        self.assertTrue(out["ok"])
        e.refresh_from_db()
        self.assertEqual(e.category, "Insurance")
        self.assertEqual(analyse(self.user)["recheck"], [])

    def test_keep_a_flagged_merchant(self):
        self.row("Harbor Insurance", "19.93", 10, category="Food & Dining")
        with mock.patch("expenses.review_suggest._ask", return_value='{"1": "Insurance"}'):
            from .review_suggest import recheck
            recheck(self.user)
        res = self.api.post("/api/statements/review/", {"action": "recheck_keep", "merchant": "Harbor Insurance"}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["recheck"], [])
        self.assertEqual(Expense.objects.get(title="Harbor Insurance").category, "Food & Dining")

    def test_ai_needs_aurora(self):
        with mock.patch("expenses.review_suggest.ai_available", return_value=False):
            self.assertEqual(self.api.post("/api/statements/review/", {"action": "recheck"}, format="json").status_code, 403)
