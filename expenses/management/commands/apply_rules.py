from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand

from expenses.card_spending import sync as card_sync
from expenses.models import MerchantRule, StatementTransaction
from expenses.rules import apply_all_rules


class Command(BaseCommand):
    help = "Re-apply every user's rules and sort card spending (safe to run again)."

    def handle(self, *args, **options):
        users = get_user_model().objects.filter(id__in=MerchantRule.objects.values("user_id").distinct())
        for user in users:
            t = apply_all_rules(user)
            if any(t.values()):
                self.stdout.write(f"user {user.id}: {t['statement_rows']} rows fixed, "
                                  f"{t['entries_removed']} entries removed, {t['entries_updated']} updated")
        self.stdout.write("Rules applied.")
        # Card purchases out of Expenses, card payments from the bank in.
        for user in get_user_model().objects.filter(id__in=StatementTransaction.objects.values("user_id").distinct()):
            c = card_sync(user)
            if c["card_rows"] or c["payments"]:
                self.stdout.write(f"user {user.id}: {c['expenses_removed']} card purchases out of expenses, "
                                  f"{c['payments']} card payments counted")
        self.stdout.write("Card spending sorted.")
        # Statements only: pay left out of income counts, employer pay is Salary.
        from expenses.models import StatementsOnly
        from expenses.statements_only import tidy_income
        for so in StatementsOnly.objects.select_related("user"):
            n, total, salary = tidy_income(so.user)
            if n or salary:
                self.stdout.write(f"user {so.user_id}: {n} deposits counted as income, {salary} filed as Salary")
