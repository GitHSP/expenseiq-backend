from datetime import date
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from assistant.advisor import _month_figures
from financial_planner.models import RecurringItem

from .models import Account, Expense, Income, MerchantRule, Statement, StatementsOnly, StatementTransaction


class IncomeReviewTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="ir@example.test", username="ir", password="x-Test-12345")
        self.api = APIClient()
        self.api.force_authenticate(self.user)
        self.acc = Account.objects.create(user=self.user, name="Chequing", kind="chequing")
        self.st = Statement.objects.create(user=self.user, account=self.acc, filename="nov.pdf",
                                           period_start=date(2026, 11, 1), period_end=date(2026, 11, 30))
        self.pay = self.row("PAYROLL DEP ACME", "1000", day=6)
        self.atm = self.row("ATM DEPOSIT MAIN ST", "300", kind="skipped")       # counts by its wording
        self.pal = self.row("Alex Example", "50", day=12)

    def row(self, text, amount, day=10, kind="income", month=11):
        inc = Income.objects.create(user=self.user, title=text, amount=D(amount), category="Other",
                                    date=date(2026, month, day)) if kind == "income" else None
        return StatementTransaction.objects.create(user=self.user, statement=self.st, account=self.acc, date=date(2026, month, day),
                                                   description=text, title=text, amount=D(amount), kind=kind, income=inc)

    def get(self, month="2026-11"):
        return self.api.get(f"/api/statements/income-review/?month={month}").data

    def post(self, **body):
        return self.api.post("/api/statements/income-review/", {"month": "2026-11", **body}, format="json")

    def same_everywhere(self, total):
        self.assertEqual(D(self.get()["total"]), D(total))
        self.assertEqual(_month_figures(self.user, "2026-11")["income"], D(total))
        summary = next(m for m in self.api.get("/api/statements/summary/").data["months"] if m["month"] == "2026-11")
        self.assertEqual(D(summary["income"]), D(total))
        self.assertEqual(D(self.api.get("/api/statements/breakdown/?month=2026-11").data["income"]), D(total))

    def test_not_income_sticks_everywhere(self):
        self.same_everywhere("1350")
        r = self.post(action="not_income", id=self.atm.id, reason="other")
        self.assertEqual(r.status_code, 200, r.data)
        self.same_everywhere("1050")
        self.assertEqual(r.data["left_out"][0]["why"], "You marked it as not income")
        # Statements only tidies deposits after every upload: it leaves this one alone.
        from .statements_only import tidy_income
        StatementsOnly.objects.create(user=self.user)
        tidy_income(self.user)
        self.same_everywhere("1050")
        self.post(action="income", id=self.atm.id)                               # and back
        self.same_everywhere("1350")

    def test_own_money_removes_the_income_entry(self):
        self.post(action="not_income", id=self.pay.id, reason="own")
        self.pay.refresh_from_db()
        self.assertEqual((self.pay.kind, self.pay.income), ("transfer", None))
        self.assertFalse(Income.objects.filter(title="PAYROLL DEP ACME").exists())
        self.same_everywhere("350")

    def test_every_deposit_from_a_friend(self):
        other = self.row("Alex Example", "70", day=3, month=10)
        r = self.post(action="not_income", id=self.pal.id, reason="friend", repeat=True)
        self.assertIn("2 deposits", r.data["message"])
        self.assertEqual(MerchantRule.objects.get().treat_as, "friend")
        other.refresh_from_db()
        self.assertIsNone(other.income)
        self.same_everywhere("1300")
        self.assertEqual(self.post(action="income", id=self.pal.id).status_code, 400)      # the rule leaves it out

    def test_own_money_rule_never_touches_spending_under_the_same_name(self):
        spent = Expense.objects.create(user=self.user, title="Alex Example", amount=D("20"), category="Other", date=date(2026, 11, 9))
        StatementTransaction.objects.create(user=self.user, statement=self.st, account=self.acc, date=date(2026, 11, 9), amount=D("-20"),
                                            description="Alex Example", title="Alex Example", kind="expense", expense=spent)
        r = self.post(action="not_income", id=self.pal.id, reason="own", repeat=True)
        self.assertIn("check new deposits yourself", r.data["message"])
        self.assertTrue(Expense.objects.filter(pk=spent.pk).exists())
        self.assertFalse(MerchantRule.objects.exists())
        self.same_everywhere("1300")

    def test_uploading_the_statement_again_keeps_the_answer(self):
        self.st.file_hash = "abc"
        self.st.save()
        self.post(action="not_income", id=self.pal.id, reason="other")
        from .views import StatementImportView
        view = StatementImportView()
        for file_hash in ("abc", "other"):                                       # the same file, then an overlapping one
            obj = Income.objects.create(user=self.user, title="Alex Example", amount=D("50"), category="Other", date=date(2026, 11, 12))
            t = [{"date": x.date, "amount": x.amount, "description": x.description, "title": x.title, "category": "", "kind": "skipped",
                  "entry": None} for x in (self.pay, self.atm)]
            t.append({"date": self.pal.date, "amount": self.pal.amount, "description": self.pal.description, "title": self.pal.title,
                      "category": "Other", "kind": "income", "entry": 0})
            view._save_statements(self.user, [{"filename": "nov.pdf", "file_hash": file_hash, "account": {"id": self.acc.id},
                                               "start": date(2026, 11, 1), "end": date(2026, 11, 30), "transactions": t, "summary": {}}], {0: obj})
            self.pal.refresh_from_db()
            self.assertEqual((self.pal.kind, self.pal.income), ("not_income", None))
            self.assertFalse(Income.objects.filter(pk=obj.pk).exists())

    def test_checked_typed_in_and_the_usual_pay(self):
        typed = Income.objects.create(user=self.user, title="Tips", amount=D("40"), category="Other", date=date(2026, 11, 20))
        self.assertEqual(D(self.get()["total"]), D("1390"))
        self.assertFalse(self.get()["checked"])
        self.assertTrue(self.post(action="checked").data["checked"])
        self.assertEqual(self.post(action="remove_typed", id=self.pay.income_id).status_code, 400)     # from a statement
        self.post(action="remove_typed", id=typed.id)
        self.same_everywhere("1350")
        rec = RecurringItem.objects.create(user=self.user, label="Job", amount=D("1"), category="income", frequency="biweekly",
                                           anchor_date=date(2026, 11, 6), average_from="ACME")
        bonus = self.row("ACME loan repaid", "500", day=20)
        self.post(action="not_income", id=bonus.id, reason="other")
        rec.refresh_from_db()
        self.assertEqual(rec.amount, D("1000"))                                  # the average leaves it out

    def test_only_own_deposits_and_good_input(self):
        out = StatementTransaction.objects.create(user=self.user, statement=self.st, account=self.acc, date=date(2026, 11, 9),
                                                  amount=D("-20"), description="SHOP", title="Shop", kind="skipped")
        for body in ({"action": "not_income", "id": out.id}, {"action": "not_income", "id": "x"}, {"action": "zap", "id": self.pay.id},
                     {"action": "not_income", "id": self.pay.id, "reason": "zap"}, {"action": "checked", "month": "2026-13"}):
            self.assertEqual(self.post(**body).status_code, 400, body)
        self.assertEqual(self.api.patch(f"/api/statements/transactions/{out.id}/", {"kind": "not_income"}, format="json").status_code, 400)
        r = self.api.patch(f"/api/statements/transactions/{self.atm.id}/", {"kind": "not_income"}, format="json")
        self.assertEqual(r.data["kind"], "not_income")
        other = get_user_model().objects.create_user(email="o@example.test", username="o", password="x-Test-12345")
        api = APIClient()
        api.force_authenticate(other)
        self.assertEqual(api.post("/api/statements/income-review/", {"action": "not_income", "id": self.pay.id}, format="json").status_code, 400)
