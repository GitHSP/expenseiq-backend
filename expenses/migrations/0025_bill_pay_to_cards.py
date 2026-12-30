"""One-time cleanup of rows already imported: payments to a card written as a bill
("INTERNET BILL PAY VISA, ...") were filed under Bills & Utilities, and a statement's
page footer was stuck to the title of a page's last row."""

import re

from django.db import migrations

BILL_PAY_CARD = re.compile(r"\bBILL ?PAY(?:MENT)?\b.{0,25}?(?:\bVISA\b(?! DEBIT)|MASTERCARD|\bAMEX\b|AMERICAN EXPRESS|\bMBNA\b)", re.I)
FOOTER = re.compile(r"\s+(?:account )?statement [a-z]{3,9}\.? \d{1,2} to [a-z]{3,9}\.? \d{1,2},? \d{4}.*$", re.I)
CARD_PAYMENT = "Credit card payment"


def forwards(apps, schema_editor):
    StatementTransaction = apps.get_model("expenses", "StatementTransaction")
    Expense = apps.get_model("expenses", "Expense")
    cards = titles = 0
    for tx in (StatementTransaction.objects.filter(kind="expense", amount__lt=0, expense__isnull=False)
               .exclude(account__kind="credit_card").exclude(expense__category=CARD_PAYMENT).iterator()):
        if BILL_PAY_CARD.search(tx.description or tx.title):
            Expense.objects.filter(id=tx.expense_id).update(category=CARD_PAYMENT)
            StatementTransaction.objects.filter(id=tx.id).update(category=CARD_PAYMENT)
            cards += 1
    for model in (StatementTransaction, Expense):
        for row in model.objects.filter(title__icontains=" statement ").iterator():
            clean = FOOTER.sub("", row.title)
            if clean and clean != row.title:
                model.objects.filter(id=row.id).update(title=clean)
                titles += 1
    if cards or titles:
        print(f"\n  Card payments filed as bills: {cards} fixed. Titles with a page footer: {titles} fixed")


class Migration(migrations.Migration):
    dependencies = [("expenses", "0024_transit_taps")]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
