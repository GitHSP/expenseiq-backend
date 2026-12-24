# expenses/models.py

from django.db   import models
from django.conf import settings


class Expense(models.Model):
    CATEGORIES = [
        ('Food & Dining',          'Food & Dining'),
        ('Transport',              'Transport'),
        ('Shopping',               'Shopping'),
        ('Entertainment',          'Entertainment'),
        ('Health',                 'Health'),
        ('Housing',                'Housing'),
        ('Education',              'Education'),
        ('Gym & Fitness',          'Gym & Fitness'),
        ('Subscriptions',          'Subscriptions'),
        ('Insurance',              'Insurance'),
        ('Clothing & Shopping',    'Clothing & Shopping'),
        ('Personal Care & Beauty', 'Personal Care & Beauty'),
        ('Gifts & Donations',      'Gifts & Donations'),
        ('Bills & Utilities',      'Bills & Utilities'),
        ('Medical & Health',       'Medical & Health'),
        ('Education & Books',      'Education & Books'),
        ('Abroad Expense',         'Abroad Expense'),
        ('Drinks & Bars',          'Drinks & Bars'),
        ('Smoke & Vape',           'Smoke & Vape'),
        ('Transfers to People',    'Transfers to People'),
        ('Loan & BNPL Payments',   'Loan & BNPL Payments'),
        ('Household',              'Household'),
        ('Other',                  'Other'),
        ('Immigration',            'Immigration'),
        ('Credit card payment',    'Credit card payment'),
    ]

    user       = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='expenses')
    title      = models.CharField(max_length=255)
    amount     = models.DecimalField(max_digits=10, decimal_places=2)
    # One of CATEGORIES or a category the user added (UserCategory); checked by the serializer.
    category   = models.CharField(max_length=50)
    date       = models.DateField()
    tags       = models.JSONField(default=list, blank=True)
    notes      = models.TextField(blank=True, default='')
    # What the user typed when it wasn't CAD (e.g. ₹7,000): shown as-is when
    # the app displays that currency. `amount` is always the CAD value.
    original_amount   = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    original_currency = models.CharField(max_length=3, blank=True, default='')
    # Typed in while the user follows statements only: it counts until the
    # statement with the same charge is uploaded, which replaces it.
    pending    = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.user.email} — {self.title} (${self.amount})"


class StatementsOnly(models.Model):
    """The user follows their statements: expenses come from uploaded
    statements, and what they type in is temporary until the statement
    arrives (unless they mark it as not on a statement, like cash)."""
    user  = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='statements_only')
    since = models.DateTimeField(auto_now_add=True)


class Income(models.Model):
    CATEGORIES = [
        ('Salary',     'Salary'),
        ('Freelance',  'Freelance'),
        ('Investment', 'Investment'),
        ('Business',   'Business'),
        ('Rental',     'Rental'),
        ('Gift',       'Gift'),
        ('Refund',     'Refund'),
        ('Other',      'Other'),
    ]
    user       = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='incomes')
    title      = models.CharField(max_length=255)
    amount     = models.DecimalField(max_digits=10, decimal_places=2)
    category   = models.CharField(max_length=50, choices=CATEGORIES)
    date       = models.DateField()
    notes      = models.TextField(blank=True, default='')
    # What the user typed when it wasn't CAD (e.g. ₹7,000): shown as-is when
    # the app displays that currency. `amount` is always the CAD value.
    original_amount   = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    original_currency = models.CharField(max_length=3, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.user.email} — {self.title} (${self.amount})"

# ─────────────────────────────────────────────
# Bank accounts and their statements
# Every uploaded statement is kept with all of its rows — including transfers
# and card payments that aren't saved as expenses — so the Accounts page can
# show each account's full history, which months are covered, and recurring
# charges like pre-authorized debits.
# ─────────────────────────────────────────────

class Account(models.Model):
    KINDS = [
        ('chequing',    'Chequing'),
        ('savings',     'Savings'),
        ('credit_card', 'Credit card'),
        ('other',       'Other'),
    ]
    user        = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='bank_accounts')
    name        = models.CharField(max_length=100)
    kind        = models.CharField(max_length=20, choices=KINDS, default='other')
    institution = models.CharField(max_length=50, blank=True, default='')
    last4       = models.CharField(max_length=4, blank=True, default='')
    # A card's Planner debt, kept up to date from its newest statement.
    debt        = models.ForeignKey('financial_planner.Debt', on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='statement_accounts')
    debt_synced_through = models.DateField(null=True, blank=True)    # period end of the statement last applied
    # No longer used (salary moved elsewhere): no upload reminders, and its last
    # balance isn't counted as money the user has now. Its history stays.
    closed      = models.BooleanField(default=False)
    # What the bank app shows now, typed in by the user (statements are weeks old),
    # and the overdraft the bank allows: available = balance + overdraft.
    current_balance    = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    balance_updated_at = models.DateTimeField(null=True, blank=True)
    overdraft_limit    = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    created_at  = models.DateTimeField(auto_now_add=True)

    def available(self):
        """Balance plus overdraft, or None until a balance is typed in."""
        if self.current_balance is None:
            return None
        return self.current_balance + (self.overdraft_limit or 0)

    class Meta:
        ordering = ['kind', 'name']
        constraints = [models.UniqueConstraint(fields=['user', 'name'], name='unique_account_name_per_user')]

    def __str__(self):
        return f"{self.user.email} — {self.name}"


class Statement(models.Model):
    user         = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='statements')
    account      = models.ForeignKey(Account, on_delete=models.CASCADE, related_name='statements')
    filename     = models.CharField(max_length=255)
    file_hash    = models.CharField(max_length=64, blank=True, default='', db_index=True)
    period_start = models.DateField()
    period_end   = models.DateField()
    # Figures printed on the statement (credit cards mostly), when found.
    previous_balance = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    new_balance      = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    minimum_payment  = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    payment_due      = models.DateField(null=True, blank=True)
    credit_limit     = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    uploaded_at  = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-period_end', '-id']

    def __str__(self):
        return f"{self.account.name} {self.period_start} – {self.period_end}"


class StatementTransaction(models.Model):
    KINDS = [
        ('expense',   'Saved as an expense'),
        ('income',    'Saved as income'),
        ('transfer',  'Transfer between own accounts'),
        ('duplicate', 'Already recorded'),
        ('skipped',   'Not saved'),
        ('card',      'Card purchase (counted when the card is paid)'),
        ('not_income', 'Not income (the user said so; never counted again on its own)'),
    ]
    user        = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='statement_transactions')
    statement   = models.ForeignKey(Statement, on_delete=models.CASCADE, related_name='transactions')
    account     = models.ForeignKey(Account, on_delete=models.CASCADE, related_name='transactions')
    date        = models.DateField()
    description = models.CharField(max_length=255)          # as printed by the bank
    title       = models.CharField(max_length=255)          # cleaned up / renamed
    amount      = models.DecimalField(max_digits=12, decimal_places=2)   # negative = money out of this account
    kind        = models.CharField(max_length=20, choices=KINDS, default='skipped')
    category    = models.CharField(max_length=50, blank=True, default='')
    expense     = models.ForeignKey(Expense, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    income      = models.ForeignKey(Income, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    # A roommate's transfer, as the user sorted it: not for the shared bills
    # (paying back a meal, say), or for another month's bills than the one it
    # posted in (September's rent arriving on Oct 2). Set by hand; rules never
    # change it, and the posted date stays as the bank printed it.
    not_for_bills = models.BooleanField(default=False)
    bills_month   = models.DateField(null=True, blank=True)     # first of the month it pays for
    # The user looked at it in Review (expenses/review.py) and left it as it is.
    reviewed      = models.BooleanField(default=False)

    class Meta:
        ordering = ['-date', 'id']
        indexes = [models.Index(fields=['account', 'date'])]

    def __str__(self):
        return f"{self.date} {self.title} {self.amount}"


# ─────────────────────────────────────────────
# The user's own tidy-up rules and budgets (set in the app or via Aurora)
# ─────────────────────────────────────────────

class MerchantRule(models.Model):
    """'Anything mentioning X': rename it, put it in a category, and/or say
    whether it's real spending or money moving between the user's own
    accounts (e.g. 'Wealthsimple is my own account'). Applies to what's
    already imported and to every future import."""
    TREAT = [
        ('',         'No change'),
        ('transfer', "Own money moving (not spending or income)"),
        ('spending', 'Real spending or income'),
        ('shared',   'Contribution toward shared bills (e.g. a roommate paying their share of rent)'),
        ('bill',     'A shared bill the user pays in full (rent, utilities); others pay them back'),
        ('friend',   'Money from a friend (not income)'),
    ]
    user       = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='merchant_rules')
    match      = models.CharField(max_length=100)                  # text in the description, any case
    rename_to  = models.CharField(max_length=120, blank=True, default='')
    category   = models.CharField(max_length=50, blank=True, default='')
    treat_as   = models.CharField(max_length=10, choices=TREAT, blank=True, default='')
    # A shared bill's part that's the user's: a fixed amount (rent 625) or a
    # percent (utilities 25). Its expense is saved at that share.
    share_amount  = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    share_percent = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['match']
        constraints = [models.UniqueConstraint(fields=['user', 'match'], name='unique_rule_match_per_user')]

    def __str__(self):
        return f"{self.user.email}: {self.match}"


class SpendingBudget(models.Model):
    """A monthly limit on a category, a theme (coffee, dining…) or a merchant."""
    user          = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='spending_budgets')
    label         = models.CharField(max_length=60)
    category      = models.CharField(max_length=50, blank=True, default='')
    theme         = models.CharField(max_length=40, blank=True, default='')
    query         = models.CharField(max_length=80, blank=True, default='')
    monthly_limit = models.DecimalField(max_digits=10, decimal_places=2)
    created_at    = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['label']
        constraints = [models.UniqueConstraint(fields=['user', 'label'], name='unique_budget_label_per_user')]

    def __str__(self):
        return f"{self.user.email}: {self.label} {self.monthly_limit}"


class UserCategory(models.Model):
    """A user's change to the expense categories: a category they added
    (is_custom, with an icon and colour), or a built-in one they've hidden."""
    user      = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='expense_categories')
    name      = models.CharField(max_length=50)
    icon      = models.CharField(max_length=30, blank=True, default='')
    color     = models.CharField(max_length=7, blank=True, default='')
    is_custom = models.BooleanField(default=False)
    hidden    = models.BooleanField(default=False)

    class Meta:
        ordering = ['name']
        constraints = [models.UniqueConstraint(fields=['user', 'name'], name='unique_category_per_user')]

    def __str__(self):
        return f"{self.user.email}: {self.name}"


class ReviewDismissed(models.Model):
    """A Review item the user said is fine, e.g. two coffees the same day that aren't
    a duplicate (expenses/review.py). key: 'expense:12,40'."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='review_dismissed')
    key = models.CharField(max_length=200)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['user', 'key'], name='unique_review_dismissed')]


class TransitTap(models.Model):
    """One line of a PRESTO card's activity (expenses/transit.py). It's detail only:
    never counted as an expense, because the card's top-ups already are."""
    KINDS = [("ride", "Fare or free transfer"), ("tap_on", "Tap on"), ("tap_off", "Tap off"),
             ("load", "Money loaded"), ("other", "Other")]
    AGENCIES = [("ttc", "TTC"), ("go", "GO Transit"), ("other", "Other")]

    user     = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='transit_taps')
    date     = models.DateField()
    time     = models.TimeField()
    kind     = models.CharField(max_length=10, choices=KINDS)
    agency   = models.CharField(max_length=10, choices=AGENCIES)
    place    = models.CharField(max_length=100, blank=True, default='')
    amount   = models.DecimalField(max_digits=8, decimal_places=2, default=0)   # charged; negative = given back
    discount = models.DecimalField(max_digits=8, decimal_places=2, default=0)

    class Meta:
        ordering = ['date', 'time', 'id']
        constraints = [models.UniqueConstraint(fields=['user', 'date', 'time', 'kind', 'agency'], name='unique_transit_tap')]
