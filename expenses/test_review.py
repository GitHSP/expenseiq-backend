from datetime import date
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from .models import Account, Expense, MerchantRule, Statement, StatementTransaction
from .review import analyse, count, resolve


class ReviewTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="rv@example.test", username="rv", password="x-Test-12345")
        self.bank = Account.objects.create(user=self.user, name="Chequing", kind="chequing")
        self.st = Statement.objects.create(user=self.user, account=self.bank, filename="jan.pdf",
                                           period_start=date(2026, 1, 1), period_end=date(2026, 1, 31))

    def row(self, title, amount, day, kind="expense", category="Other", expense=True):
        e = None
        if expense:
            e = Expense.objects.create(user=self.user, title=title, amount=D(amount), category=category,
                                       date=date(2026, 1, day), notes="Imported from jan.pdf")
        return StatementTransaction.objects.create(user=self.user, statement=self.st, account=self.bank,
                                                   date=date(2026, 1, day), description=title.upper(), title=title,
                                                   amount=-D(amount), kind=kind, category=category, expense=e)

    def test_duplicates_keep_the_statement_copy(self):
        t = self.row("Netflix", "16.99", 5, category="Subscriptions")
        typed = Expense.objects.create(user=self.user, title="netflix", amount=D("16.99"), category="Subscriptions",
                                       date=date(2026, 1, 4))
        Expense.objects.create(user=self.user, title="Coffee", amount=D("16.99"), category="Food & Dining",
                               date=date(2026, 1, 20))                      # far apart: not a duplicate
        d = analyse(self.user)["duplicates"]
        self.assertEqual(len(d), 1)
        self.assertEqual((d[0]["keep"], d[0]["remove"], d[0]["sure"]), (t.expense_id, [typed.id], True))
        resolve(self.user, "remove_expenses", ids=d[0]["remove"])
        self.assertFalse(Expense.objects.filter(id=typed.id).exists())
        self.assertEqual(analyse(self.user)["duplicates"], [])

    def test_not_a_duplicate_is_remembered(self):
        for _ in range(2):
            Expense.objects.create(user=self.user, title="Coffee", amount=D("4.50"), category="Food & Dining",
                                   date=date(2026, 1, 9))
        d = analyse(self.user)["duplicates"]
        self.assertFalse(d[0]["sure"])
        resolve(self.user, "not_duplicate", merchant=d[0]["key"])
        self.assertEqual(analyse(self.user)["duplicates"], [])

    def test_already_recorded_with_its_entry_gone_is_not_counted(self):
        t = self.row("Hydro", "80.00", 12, kind="duplicate", expense=False)
        nc = analyse(self.user)["not_counted"]
        self.assertEqual([x["id"] for x in nc], [t.id])
        resolve(self.user, "count", ids=[t.id], category="Bills & Utilities", remember=False)
        t.refresh_from_db()
        self.assertEqual((t.kind, t.expense.amount, t.expense.category), ("expense", D("80.00"), "Bills & Utilities"))
        self.assertEqual(analyse(self.user)["not_counted"], [])

    def test_a_purchase_filed_as_a_transfer_is_not_counted(self):
        a = self.row("Retail Purchase Presto", "10", 5, kind="transfer", category="Transport", expense=False)
        b = self.row("Debit Purchase Sample Shop", "30", 6, kind="transfer", expense=False)
        self.row("Internet Transfer", "50", 7, kind="transfer", expense=False)
        self.row("Retail Purchase Own Wallet", "50", 8, kind="transfer", expense=False)
        MerchantRule.objects.create(user=self.user, match="own wallet", treat_as="transfer")
        self.assertEqual([(n["id"], n["why"]) for n in analyse(self.user)["not_counted"]], [(a.id, "purchase"), (b.id, "purchase")])
        resolve(self.user, "count", ids=[a.id], category="Transport", remember=False)
        resolve(self.user, "leave", ids=[b.id])
        self.assertEqual(analyse(self.user)["not_counted"], [])
        self.assertEqual(Expense.objects.get().amount, D("10"))

    def test_a_group_lists_its_transactions_and_one_can_differ(self):
        a, b = self.row("Sample Shop", "10", 5), self.row("Sample Shop", "30", 9)
        g = analyse(self.user)["to_review"][0]
        self.assertEqual([(r["id"], r["date"], r["amount"], r["text"], r["account"]) for r in g["rows"]],
                         [(b.id, "2026-01-09", "30.00", "SAMPLE SHOP", "Chequing"), (a.id, "2026-01-05", "10.00", "SAMPLE SHOP", "Chequing")])
        resolve(self.user, "categorize", ids=[b.id], category="Shopping", merchant="Sample Shop", remember=False)
        self.assertEqual([r["id"] for r in analyse(self.user)["to_review"][0]["rows"]], [a.id])   # the other still waits
        self.assertFalse(MerchantRule.objects.exists())

    def test_flagged_merchants_list_their_expenses(self):
        from .review import _with_rows
        t = self.row("Sample Shop", "10", 5)
        self.assertEqual([r["id"] for r in _with_rows(self.user, [{"ids": [t.expense_id, 999999]}])[0]["rows"]], [t.expense_id])

    def test_one_answer_covers_every_month_and_future(self):
        a = self.row("TIM HORTONS #1234", "3.20", 3)
        b = self.row("TIM HORTONS #5678", "4.10", 17)
        g = [x for x in analyse(self.user)["to_review"] if x["kind"] == "uncategorized"]
        self.assertEqual((len(g), g[0]["merchant"], g[0]["count"]), (1, "TIM HORTONS", 2))
        r = resolve(self.user, "categorize", ids=g[0]["ids"], category="Food & Dining", merchant=g[0]["merchant"])
        self.assertTrue(r["ok"], r)
        for t in (a, b):
            t.expense.refresh_from_db()
            self.assertEqual(t.expense.category, "Food & Dining")
        self.assertTrue(MerchantRule.objects.filter(user=self.user, match="TIM HORTONS", category="Food & Dining").exists())
        self.assertEqual(count(self.user), 0)

    def test_money_out_not_saved(self):
        t = self.row("E-TRANSFER JOHN", "50.00", 8, kind="skipped", expense=False)
        g = [x for x in analyse(self.user)["to_review"] if x["kind"] == "not_saved"]
        self.assertEqual(g[0]["ids"], [t.id])
        resolve(self.user, "leave", ids=[t.id])
        self.assertEqual(count(self.user), 0)

    def test_api_and_tools(self):
        self.row("Shop", "10.00", 2)
        api = APIClient()
        api.force_authenticate(self.user)
        self.assertEqual(api.get("/api/statements/review/?count=1").data["count"], 1)
        self.assertEqual(api.post("/api/statements/review/", {"action": "categorize", "ids": [], "category": "Nope"},
                                  format="json").status_code, 400)
        from assistant.tools import MUTATING_TOOLS, TOOL_HANDLERS
        self.assertIn("resolve_review", MUTATING_TOOLS)
        self.assertTrue(TOOL_HANDLERS["get_review"](self.user)["ok"])

    def test_bank_wording_never_becomes_a_rule(self):
        a = self.row("Intl Visa Deb Retail Purchase", "12.00", 6)
        g = analyse(self.user)["to_review"][0]
        self.assertTrue(g["generic"])
        resolve(self.user, "categorize", ids=g["ids"], category="Shopping", merchant=g["merchant"])
        self.assertFalse(MerchantRule.objects.filter(user=self.user).exists())
        a.expense.refresh_from_db()
        self.assertEqual(a.expense.category, "Shopping")
