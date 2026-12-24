import importlib.util
import unittest
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.test import TestCase

from financial_planner.models import Debt

from .accounts import _last4, guess_account, match_existing_account, statement_period, statement_summary
from .card_debts import payments_since, sync_debt
from .models import Account, Statement, StatementTransaction
from .statement_import import TRANSFER_PATTERNS, parse_statement


@unittest.skipUnless(importlib.util.find_spec("reportlab"), "reportlab not installed")
class AmexStatementTests(TestCase):
    """Amex Canada's own PDF layout (the rows themselves are checked by the corpus test)."""

    def read(self, plan_it=False):
        from tools.statement_qa.corpus import amex_ca_pdf
        rows, info = parse_statement("Statement.pdf", amex_ca_pdf(plan_it).content)
        return rows, info, guess_account("Statement.pdf", info, rows)

    def test_card_period_and_figures(self):
        rows, info, guess = self.read()
        self.assertEqual((guess["name"], guess["kind"], guess["last4"]), ("American Express Card •1234", "credit_card", "1234"))
        self.assertEqual(statement_period(info, rows), (date(2026, 11, 22), date(2026, 12, 21)))
        self.assertEqual(statement_summary(info, rows, "credit_card"),
                         {"previous_balance": D("695.51"), "new_balance": D("612.73"), "minimum_payment": D("10.00"),
                          "payment_due": date(2027, 1, 11), "credit_limit": D("1000.00")})
        self.assertEqual(rows[0]["description"], "PAYMENT RECEIVED - THANK YOU")          # no reference number

    def test_plan_it_rows_count_once_and_the_balance_adds_up(self):
        rows, info, _ = self.read(plan_it=True)
        plans = [r for r in rows if "INSTALLMENT PLAN" in r["description"]]
        self.assertEqual([r["amount"] for r in plans], [D("251.87")])
        self.assertTrue(TRANSFER_PATTERNS.search(plans[0]["description"]))                # moved, not income
        self.assertEqual(statement_summary(info, rows, "credit_card")["previous_balance"], D("695.51"))

    def test_the_planner_debt_and_the_banks_payment_line(self):
        user = get_user_model().objects.create_user(email="ax@example.test", username="ax", password="x-Test-12345")
        debt = Debt.objects.create(user=user, name="Amex", debt_type="credit_card", current_balance=D("1"),
                                   annual_interest_rate=D("20"), minimum_payment=D("1"))
        card = Account.objects.create(user=user, name="American Express Card •1234", institution="American Express",
                                      kind="credit_card", last4="1234")
        today = date.today()
        Statement.objects.create(user=user, account=card, filename="s.pdf", period_start=today, period_end=today, new_balance=D("612.73"),
                                 minimum_payment=D("10"), payment_due=date(2027, 1, 11), credit_limit=D("1000"))
        sync_debt(card)
        debt.refresh_from_db()
        self.assertEqual((debt.current_balance, debt.minimum_payment, debt.due_day, debt.credit_limit),
                         (D("612.73"), D("10.00"), 11, D("1000.00")))
        bank = Account.objects.create(user=user, name="Chequing", kind="chequing")
        st = Statement.objects.create(user=user, account=bank, filename="b.pdf", period_start=today, period_end=today)
        StatementTransaction.objects.create(user=user, account=bank, statement=st, date=today, title="AMEX BANK OF CANADA PAYMENT",
                                            description="AMEX BANK OF CANADA PAYMENT", amount=D("-50"), kind="transfer")
        self.assertEqual([t.amount for t in payments_since(card, date(2026, 1, 1))], [D("-50")])


class AmexAccountTests(TestCase):
    def test_numbers(self):
        for text in ("XXXX XXXXX6 01234", "XXXX-XXXXXX-01234", "3733 XXXXXX 01234", "XXXXXXXXXX01234"):
            self.assertEqual(_last4(f"Account Number {text} Nov 22, 2026"), "1234", text)
        self.assertEqual(_last4("4500 XXXX XXXX 9876"), "9876")

    def test_a_card_added_before_its_number_was_known_is_the_same_card(self):
        guess = {"institution": "American Express", "kind": "credit_card", "last4": "1234", "name": "American Express Card •1234"}
        old = SimpleNamespace(name="American Express Card", institution="American Express", kind="credit_card", last4="")
        self.assertIs(match_existing_account([old], guess), old)
        other = SimpleNamespace(name="American Express Card •5678", institution="American Express", kind="credit_card", last4="5678")
        self.assertIsNone(match_existing_account([other], guess))
        self.assertIsNone(match_existing_account([old, other], guess))
