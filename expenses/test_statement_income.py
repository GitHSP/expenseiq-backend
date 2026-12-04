from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from .models import Income, MerchantRule, StatementTransaction


class StatementIncomeTests(TestCase):
    """Statements only: every deposit is income, except own transfers,
    refunds, roommates and friends."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(username="i@example.com", email="i@example.com", password="pw-12345678")
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def statement(self, name, kind, account, end, rows):
        """rows: (date, description, amount, row kind, import or None)"""
        txs = []
        for d, desc, amount, row_kind, imp in rows:
            t = {"date": d, "description": desc, "title": desc.title(), "amount": amount, "kind": row_kind}
            if imp:
                t["import"] = {"kind": imp[0], "title": desc.title(), "category": imp[1]}
            txs.append(t)
        res = self.client.post("/api/statements/import/", {"statements": [{
            "filename": name, "file_hash": f"h-{name}", "period_start": rows[0][0], "period_end": end,
            "account": {"name": account, "kind": kind, "institution": "Bank"},
            "transactions": txs}]}, format="json")
        self.assertEqual(res.status_code, 201, res.data)

    def typed_income(self, title, amount, day):
        res = self.client.post("/api/income/", {"title": title, "amount": amount, "category": "Salary", "date": day},
                               format="json")
        self.assertEqual(res.status_code, 201, res.data)

    def test_switch_turns_deposits_into_income_except_friends_and_refunds(self):
        MerchantRule.objects.create(user=self.user, match="pat friend", treat_as="friend")
        self.typed_income("Pay", "1500.00", "2026-11-14")
        self.statement("chq-nov.pdf", "chequing", "Chequing", "2026-11-30", [
            ("2026-11-14", "PAYROLL ACME", "1500.00", "duplicate", None),           # typed in already
            ("2026-11-18", "E-TRANSFER JORDAN SIDE GIG", "200.00", "skipped", None),
            ("2026-11-19", "E-TRANSFER PAT FRIEND", "50.00", "skipped", None),
            ("2026-11-20", "AMAZON REFUND", "30.00", "skipped", None),
            ("2026-11-21", "FROM SAVINGS", "400.00", "transfer", None),
        ])
        before = self.client.get("/api/expenses/statements-only/").data
        self.assertEqual((before["income_typed_in"], before["deposits_to_income"]), (1, 2))

        res = self.client.post("/api/expenses/statements-only/", {"on": True}, format="json")
        self.assertEqual((res.data["income_removed"], res.data["deposits_to_income"]), (1, 2))
        left = {(i.title, i.amount, i.category) for i in Income.objects.filter(user=self.user)}
        self.assertEqual(left, {("Payroll Acme", Decimal("1500.00"), "Salary"),
                                ("E-Transfer Jordan Side Gig", Decimal("200.00"), "Other")})
        self.assertEqual(StatementTransaction.objects.get(description="E-TRANSFER PAT FRIEND").kind, "skipped")

        summary = self.client.get("/api/statements/summary/").data
        self.assertEqual(summary["months"][0]["income"], "1700.00")

    def test_a_friend_rule_takes_the_income_back_out(self):
        self.statement("chq.pdf", "chequing", "Chequing", "2026-11-30", [
            ("2026-11-19", "E-TRANSFER SAM KEY", "60.00", "income", ("income", "Other")),
        ])
        self.assertEqual(Income.objects.filter(user=self.user).count(), 1)
        res = self.client.post("/api/statements/rules/", {"match": "sam key", "treat_as": "friend"}, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(Income.objects.filter(user=self.user).count(), 0)
        tx = StatementTransaction.objects.get(description="E-TRANSFER SAM KEY")
        self.assertEqual((tx.kind, tx.category), ("skipped", "From friends"))

    def test_breakdown_sorts_one_month(self):
        self.statement("visa.pdf", "credit_card", "Visa", "2026-11-30", [
            ("2026-11-03", "LOBLAWS", "-80.00", "expense", ("expense", "Household")),
            ("2026-11-05", "LEMFI TRANSFER", "-300.00", "expense", ("expense", "Abroad Expense")),
            ("2026-11-10", "INTEREST CHARGES", "-25.00", "skipped", None),
            ("2026-11-12", "PAYMENT THANK YOU", "500.00", "transfer", None),
            ("2026-11-13", "STORE RETURN", "10.00", "skipped", None),
        ])
        self.statement("chq.pdf", "chequing", "Chequing", "2026-11-30", [
            ("2026-11-01", "PAYROLL ACME", "2000.00", "income", ("income", "Salary")),
            ("2026-11-04", "HARDWARE STORE", "-60.00", "expense", ("expense", "Household")),
            ("2026-11-06", "LEMFI TRANSFER", "-200.00", "expense", ("expense", "Abroad Expense")),
            ("2026-11-08", "MONTHLY FEE", "-4.00", "skipped", None),
            ("2026-11-12", "PAYMENT VISA", "-500.00", "transfer", None),
            ("2026-11-15", "TO SAVINGS", "-100.00", "transfer", None),
        ])
        data = self.client.get("/api/statements/breakdown/?month=2026-11").data
        sections = {s["key"]: s for s in data["sections"]}
        groups = {g["name"]: g["total"] for g in sections["spending"]["groups"]}
        # Card purchases aren't here: the payment to the card is.
        self.assertEqual(groups, {"Household": "60.00"})
        self.assertEqual(sections["abroad"]["total"], "200.00")
        self.assertEqual(sections["charges"]["total"], "4.00")
        self.assertEqual(sections["cards"]["groups"][0]["name"], "Visa payment")
        self.assertEqual(sections["cards"]["total"], "500.00")
        self.assertEqual(sections["transfers"]["total"], "100.00")
        self.assertEqual((data["spent"], data["income"], data["bank_out"]), ("764.00", "2000.00", "864.00"))

    def test_preview_ticks_every_deposit_after_the_switch(self):
        from .models import StatementsOnly
        from .rules import apply_to_preview
        MerchantRule.objects.create(user=self.user, match="pat friend", treat_as="friend")
        rows = lambda: [{"file": 0, "signed_amount": "200.00", "raw_description": d, "title": d}
                        for d in ("E-TRANSFER JORDAN", "E-TRANSFER PAT FRIEND", "AMAZON REFUND")]
        before = [r.get("not_income") for r in apply_to_preview(self.user, rows(), {0: "chequing"})]
        self.assertEqual(before, ["other", "friend", "refund"])
        StatementsOnly.objects.create(user=self.user)
        after = [r.get("not_income") for r in apply_to_preview(self.user, rows(), {0: "chequing"})]
        self.assertEqual(after, [None, "friend", "refund"])

    def test_deposits_whose_typed_entry_was_deleted_still_count(self):
        self.typed_income("Pay", "1250.00", "2026-11-13")
        self.statement("chq-a.pdf", "chequing", "Chequing", "2026-11-20", [
            ("2026-11-13", "PAY EMPLOYER LTD", "1250.00", "duplicate", None),     # matched the typed entry
        ])
        self.statement("chq-b.pdf", "chequing", "Chequing", "2026-11-30", [
            ("2026-11-13", "PAY EMPLOYER LTD", "1250.00", "duplicate", None),     # overlapping statement copy
        ])
        Income.objects.filter(user=self.user).delete()                         # the user deleted typed income first
        res = self.client.post("/api/expenses/statements-only/", {"on": True}, format="json")
        self.assertEqual(res.data["deposits_to_income"], 1)
        self.assertEqual(list(Income.objects.filter(user=self.user).values_list("amount", flat=True)), [Decimal("1250.00")])

    def test_after_the_switch_the_button_counts_what_was_left_out(self):
        from .models import StatementsOnly
        self.statement("chq.pdf", "chequing", "Chequing", "2026-11-30", [
            ("2026-11-30", "ATM DEPOSIT BRANCH", "150.00", "duplicate", None),
            ("2026-11-27", "PAY EMPLOYER LTD", "1375.00", "duplicate", None),
        ])
        StatementsOnly.objects.create(user=self.user)
        self.typed_income("Cash job", "1375.00", "2026-11-27")             # typed after the switch: it stays
        self.assertEqual(self.client.get("/api/expenses/statements-only/").data["deposits_to_income"], 1)
        res = self.client.post("/api/expenses/statements-only/", {"deposits": True}, format="json")
        self.assertEqual((res.data["deposits_counted"], res.data["deposits_to_income"]), (1, 0))
        self.assertEqual(sorted(Income.objects.filter(user=self.user).values_list("amount", flat=True)),
                         [Decimal("150.00"), Decimal("1375.00")])

    def test_pay_left_unticked_counts_as_income_and_employer_pay_is_salary(self):
        self.client.post("/api/expenses/statements-only/", {"on": True}, format="json")
        self.statement("chq-dec.pdf", "chequing", "Chequing", "2026-12-31", [
            ("2026-12-05", "ACME WIDGETS LTD", "1250.00", "skipped", ("income", "Other")),
            ("2026-12-12", "PAY ACME WIDGETS LTD", "1375.00", "skipped", None),        # unticked on import
            ("2026-12-14", "E-TRANSFER SOMEONE", "40.00", "skipped", None),            # unticked: stays out
        ])
        got = {(i.title, i.amount, i.category) for i in Income.objects.filter(user=self.user)}
        self.assertEqual(got, {("Acme Widgets Ltd", Decimal("1250.00"), "Salary"),
                               ("Pay Acme Widgets Ltd", Decimal("1375.00"), "Salary")})
        b = self.client.get("/api/statements/breakdown/", {"month": "2026-12"}).data
        self.assertEqual(b["income"], "2625.00")
