from django.db import models
from django.core.validators import MinValueValidator
from decimal import Decimal
from django.conf import settings

class Debt(models.Model):
    """
    Represents a single debt account (credit card, loan, etc.)
    """

    DEBT_TYPE_CHOICES = [
        ("credit_card", "Credit Card"),
        ("loan", "Loan"),
        ("line_of_credit", "Line of Credit"),
        ("other", "Other"),
    ]


    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="debts")
    name = models.CharField(max_length=100)  # e.g. "CIBC Visa"
    debt_type = models.CharField(max_length=20, choices=DEBT_TYPE_CHOICES, default="credit_card")
    current_balance = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(Decimal("0.00"))])
    annual_interest_rate = models.DecimalField(max_digits=5, decimal_places=2)  # e.g. 21.99
    minimum_payment = models.DecimalField(max_digits=8, decimal_places=2)
    credit_limit = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)  # for credit cards
    due_day = models.PositiveSmallIntegerField(null=True, blank=True)  # day of month payment is due
    avalanche_order = models.PositiveSmallIntegerField(default=1)  # 1 = highest priority
    # The user's own order (1 = pay off first). When any debt has one, the user's
    # order is used instead of highest interest first; see recalculate_avalanche_order.
    priority = models.PositiveSmallIntegerField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    paid_off_date = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True)

    # A debt the user pays in another currency (e.g. an education loan in
    # INR): the amounts as they typed them. The CAD fields above stay the
    # ones totals and interest use; when those change (interest, a payment,
    # a statement) the originals change by the same proportion.
    original_currency        = models.CharField(max_length=3, blank=True, default="")
    original_current_balance = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    original_minimum_payment = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    original_credit_limit    = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["avalanche_order"]
        unique_together = ["user", "name"]

    def __str__(self):
        return f"{self.name} — ${self.current_balance}"

    ORIGINAL_FIELDS = ("current_balance", "minimum_payment", "credit_limit")

    def save(self, *args, **kwargs):
        # CAD amounts changed without new originals (interest, a ticked
        # payment, a statement): move the originals by the same proportion.
        if self.pk and self.original_currency and not getattr(self, "_originals_given", False):
            old = type(self).objects.filter(pk=self.pk).values(
                *self.ORIGINAL_FIELDS, *(f"original_{f}" for f in self.ORIGINAL_FIELDS)).first()
            if old:
                rate = (old["original_current_balance"] / old["current_balance"]
                        if old["current_balance"] and old["original_current_balance"] is not None else None)
                touched = []
                for f in self.ORIGINAL_FIELDS:
                    new, was, orig = getattr(self, f), old[f], old[f"original_{f}"]
                    if new == was:
                        continue
                    if new is None:
                        value = None
                    elif was and orig is not None:
                        value = (orig * Decimal(new) / Decimal(was)).quantize(Decimal("0.01"))
                    elif rate is not None:
                        value = (Decimal(new) * rate).quantize(Decimal("0.01"))
                    else:
                        continue
                    setattr(self, f"original_{f}", value)
                    touched.append(f"original_{f}")
                if touched and kwargs.get("update_fields") is not None:
                    kwargs["update_fields"] = list(set(kwargs["update_fields"]) | set(touched))
        super().save(*args, **kwargs)

    @property
    def monthly_interest_rate(self):
        return self.annual_interest_rate / Decimal("12") / Decimal("100")

    @property
    def utilization_percent(self):
        if self.credit_limit and self.credit_limit > 0:
            return round((self.current_balance / self.credit_limit) * 100, 1)
        return None

    @property
    def monthly_interest_amount(self):
        """Interest charged this month before payment."""
        return round(self.current_balance * self.monthly_interest_rate, 2)


class EmergencyFund(models.Model):
    """
    Tracks the emergency fund balance over time.
    Target: $1,000. Once hit, all bonus income goes to CIBC (avalanche target).
    """

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="emergency_fund")
    current_balance = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    target_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("1000.00"))
    monthly_contribution = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal("100.00"))
    # The most of each bonus paycheque (the third in a month) that goes to the fund; the
    # rest stays in the bank. Empty: all of it, as far as the month allows.
    bonus_limit = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True,
                                      validators=[MinValueValidator(Decimal("0"))])

    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Emergency Fund — ${self.current_balance} / ${self.target_amount}"

    @property
    def is_funded(self):
        return self.current_balance >= self.target_amount

    @property
    def progress_percent(self):
        if self.target_amount > 0:
            return min(round((self.current_balance / self.target_amount) * 100, 1), 100)
        return 0


class MonthlyPlan(models.Model):
    """
    The master plan for a given month.
    Stores income, total expenses and surplus. Groups the monthly checklist.
    """

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="monthly_plans")
    year = models.PositiveSmallIntegerField()
    month = models.PositiveSmallIntegerField()  # 1–12

    freelance_income = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))

    # Summary totals (editable — no longer auto-derived from a paycheck breakdown)
    total_income = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    total_fixed_expenses = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    total_debt_payments = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    surplus_to_avalanche = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    emergency_fund_contribution = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("100.00"))

    # Status
    is_finalized = models.BooleanField(default=False)  # locked once month is over
    notes = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ["user", "year", "month"]
        ordering = ["year", "month"]

    def __str__(self):
        return f"{self.year}-{self.month:02d} Plan"

    @property
    def effective_income(self):
        return self.total_income + self.freelance_income


class RecurringItem(models.Model):
    """
    A payment (or income source) that repeats every month — rent, bills,
    transfers, salary. Each month's checklist is built from these plus the
    user's active debts, so edits here carry into every future month.
    """

    CATEGORY_CHOICES = [
        ("fixed_expense", "Fixed Expense"),
        ("temp_payment", "Temporary Payment"),
        ("auto_debit", "Auto Debit"),
        ("transfer", "Transfer"),
        ("income", "Income"),
    ]

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="recurring_items")
    label = models.CharField(max_length=200)
    amount = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(Decimal("0.00"))])
    due_day = models.PositiveSmallIntegerField(null=True, blank=True)
    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES, default="fixed_expense")
    # What the user typed when it wasn"t CAD (e.g. ₹7,000): shown as-is when
    # the app displays that currency. `amount` is always the CAD value.
    original_amount   = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    original_currency = models.CharField(max_length=3, blank=True, default="")
    # How often it comes: monthly on due_day, every 1 or 2 weeks counted
    # from anchor_date (a known payday), or a monthly estimate that varies
    # (tips). The amount is per occurrence (per pay for weekly/biweekly).
    FREQUENCY_CHOICES = [
        ("monthly",  "Monthly"),
        ("biweekly", "Every 2 weeks"),
        ("weekly",   "Weekly"),
        ("varies",   "Varies (monthly estimate)"),
        ("quarterly", "Every 3 months"),
        ("halfyear",  "Every 6 months"),
        ("yearly",    "Yearly"),
    ]
    # Months between payments for the ones that skip months (counted from anchor_date, the first).
    MONTH_STEP = {"quarterly": 3, "halfyear": 6, "yearly": 12}
    frequency   = models.CharField(max_length=10, choices=FREQUENCY_CHOICES, default="monthly")
    anchor_date = models.DateField(null=True, blank=True)
    # Pay or a bill that changes every time (hourly work, utilities): words from
    # the statement line as the bank prints it. When set, `amount` is kept at the
    # average of the last few matching lines in the uploaded statements.
    average_from = models.CharField(max_length=100, blank=True, default="")
    average_of   = models.PositiveSmallIntegerField(default=0)    # how many deposits the average used
    # The debt this pays (an education loan's EMI): the checklist item becomes
    # that debt's payment — counted once, and ticking it lowers the balance.
    debt = models.ForeignKey("Debt", on_delete=models.SET_NULL, null=True, blank=True, related_name="recurring_payments")
    is_auto_debit = models.BooleanField(default=False)
    paid_by_card = models.BooleanField(default=False)      # doesn't leave the bank on its date
    is_active = models.BooleanField(default=True)
    # The last day it's paid (a subscription or EMI that stops): no payment after it.
    # A payment linked to an RD, chit or insurance also stops after that's last payment.
    ends_on = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["due_day", "label"]

    def __str__(self):
        return f"{self.label} ({self.amount})"


class ChecklistItem(models.Model):
    """
    Interactive monthly checklist item (☐ → ✅).
    Each item belongs to a MonthlyPlan and can optionally link to a Debt.
    """

    CATEGORY_CHOICES = [
        ("savings", "Savings"),
        ("debt_min", "Debt Minimum"),
        ("debt_extra", "Debt Extra Payment"),
        ("fixed_expense", "Fixed Expense"),
        ("temp_payment", "Temporary Payment"),
        ("auto_debit", "Auto Debit ⚠️"),
        ("transfer", "Transfer"),
        ("income", "Income Received"),
    ]

    monthly_plan = models.ForeignKey(MonthlyPlan, on_delete=models.CASCADE, related_name="checklist_items")

    label = models.CharField(max_length=200)  # e.g. "Pay CIBC minimum $71.03"
    amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    # What the user typed when it wasn"t CAD (e.g. ₹7,000): shown as-is when
    # the app displays that currency. `amount` is always the CAD value.
    original_amount   = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    original_currency = models.CharField(max_length=3, blank=True, default="")
    due_day = models.PositiveSmallIntegerField(null=True, blank=True)
    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES)
    is_auto_debit = models.BooleanField(default=False)  # triggers ⚠️ warning
    is_completed = models.BooleanField(default=False)
    completed_at = models.DateTimeField(null=True, blank=True)
    # What was actually paid when it was ticked, if not the planned amount (an extra card payment).
    paid_amount  = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    # Whether ticking it lowered the debt's balance (False: left for the statement).
    balance_adjusted = models.BooleanField(default=True)
    sort_order = models.PositiveSmallIntegerField(default=0)

    linked_debt = models.ForeignKey(
        Debt,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="checklist_items",
    )

    # Set when the item was generated from a RecurringItem, so the month's
    # checklist can be re-synced after the recurring list changes.
    recurring_item = models.ForeignKey(
        RecurringItem,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="checklist_items",
    )

    class Meta:
        ordering = ["sort_order", "due_day"]

    def __str__(self):
        status = "✅" if self.is_completed else "☐"
        return f"{status} {self.label}"


class Investment(models.Model):
    """
    Savings that grow over years: an insurance policy with a cash value, a
    chit, or a recurring deposit. Amounts are kept in the investment's own
    currency (an Indian RD stays in rupees); the app converts for totals.
    The figures it works out (paid so far, maturity, value) are in
    financial_planner/investments.py.
    """

    KIND_CHOICES = [("insurance", "Insurance"), ("chit", "Chit"), ("rd", "Recurring deposit"),
                    ("fd", "Fixed deposit"), ("portfolio", "Investment account")]
    # An investment account's tax wrapper (Canada): the registered ones have contribution room.
    ACCOUNT_TYPE_CHOICES = [("", "—"), ("tfsa", "TFSA"), ("fhsa", "FHSA"), ("rrsp", "RRSP"),
                            ("non_registered", "Non-registered")]
    PAYOUT_CHOICES = [("", "Reinvested (paid at maturity)"), ("monthly", "Paid out monthly"),
                      ("quarterly", "Paid out quarterly"), ("yearly", "Paid out yearly")]
    FREQUENCY_CHOICES = [("weekly", "Weekly"), ("biweekly", "Every 2 weeks"), ("monthly", "Monthly"),
                         ("quarterly", "Quarterly"), ("half_yearly", "Half-yearly"), ("yearly", "Yearly")]
    COMPOUNDING_CHOICES = [("quarterly", "Quarterly"), ("monthly", "Monthly"), ("yearly", "Yearly")]
    DEPOSIT_CHOICES = [("", "Not deposited"), ("chit_company", "With the chit company"), ("bank", "Bank FD")]

    user       = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="investments")
    kind       = models.CharField(max_length=10, choices=KIND_CHOICES)
    name       = models.CharField(max_length=100)
    provider   = models.CharField(max_length=100, blank=True, default="")    # iA, Equitable, KSFE, SBI...
    currency   = models.CharField(max_length=3, default="CAD")
    start_date = models.DateField()
    # Planner's recurring payment for it (premium, instalment), when there is one.
    recurring_item = models.ForeignKey(RecurringItem, on_delete=models.SET_NULL, null=True, blank=True,
                                       related_name="investments")

    # Premium (insurance), monthly instalment (chit) or deposit (RD), and how often it's paid.
    payment           = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    payment_frequency = models.CharField(max_length=12, choices=FREQUENCY_CHOICES, default="monthly")
    rate              = models.DecimalField(max_digits=6, decimal_places=3, default=Decimal("0.000"))  # % a year

    # Insurance
    policy_type    = models.CharField(max_length=50, blank=True, default="")    # universal life, endowment...
    paying_years   = models.PositiveSmallIntegerField(null=True, blank=True)   # years premiums are paid
    term_years     = models.PositiveSmallIntegerField(null=True, blank=True)   # years until it matures
    sum_assured    = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    current_value  = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)  # cash value
    current_value_date = models.DateField(null=True, blank=True)
    maturity_value = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)  # as quoted
    # From the yearly statement: what comes out of the fund each year (cost of
    # insurance + policy fee + premium tax), and the charge for cancelling now.
    yearly_cost      = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    surrender_charge = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    # A universal life policy's own figures (cost of insurance table, surrender
    # charges, statement values, illustration), pasted by the user: policy_plan.py.
    plan = models.JSONField(default=dict, blank=True)

    # Chit (`months` is also an RD's tenure)
    months       = models.PositiveSmallIntegerField(null=True, blank=True)
    chit_value   = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    prized       = models.BooleanField(default=False)
    prized_date  = models.DateField(null=True, blank=True)
    prize_amount = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    deposit_where  = models.CharField(max_length=12, choices=DEPOSIT_CHOICES, blank=True, default="")
    deposit_amount = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    deposit_rate   = models.DecimalField(max_digits=6, decimal_places=3, null=True, blank=True)
    deposit_start  = models.DateField(null=True, blank=True)

    # RD and FD (an FD's amount deposited is `payment`, its tenure `months`)
    compounding = models.CharField(max_length=10, choices=COMPOUNDING_CHOICES, default="quarterly")
    interest_payout = models.CharField(max_length=10, choices=PAYOUT_CHOICES, blank=True, default="")

    is_active  = models.BooleanField(default=True)
    # Counts as the emergency fund: the fund's balance is what these are worth now,
    # and their own deposits are its monthly contribution.
    in_emergency_fund = models.BooleanField(default=False)
    # Investment account (e.g. a Wealthsimple TFSA): its type, and the contribution room
    # CRA showed on a date; deposits after that date use it up.
    account_type      = models.CharField(max_length=16, choices=ACCOUNT_TYPE_CHOICES, blank=True, default="")
    contribution_room = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    room_as_of        = models.DateField(null=True, blank=True)
    # What it holds and each one's target %: [{"symbol": "XBB.TRT", "target": 16}, ...]
    holdings          = models.JSONField(default=list, blank=True)
    notes      = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["kind", "start_date", "name"]

    def __str__(self):
        return f"{self.name} ({self.get_kind_display()})"


class InvestmentPayment(models.Model):
    """One instalment actually paid — a chit's, which changes every month."""

    investment = models.ForeignKey(Investment, on_delete=models.CASCADE, related_name="payments")
    date       = models.DateField()
    amount     = models.DecimalField(max_digits=14, decimal_places=2, validators=[MinValueValidator(Decimal("0.00"))])
    note       = models.CharField(max_length=200, blank=True, default="")

    class Meta:
        ordering = ["date", "id"]


class NetWorthSnapshot(models.Model):
    """Net worth for one month: bank balances and debts in CAD, investments by
    currency (converted at today's rates when shown). `estimated` = worked out
    from statements for a month before snapshots started."""
    user        = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="net_worth_snapshots")
    month       = models.DateField()                       # first of the month
    banks       = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    debts       = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    investments = models.JSONField(default=dict, blank=True)  # {"CAD": "1200.00", "INR": "50000.00"}
    estimated   = models.BooleanField(default=False)
    updated_at  = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["month"]
        constraints = [models.UniqueConstraint(fields=["user", "month"], name="one_net_worth_snapshot_per_month")]

    def __str__(self):
        return f"{self.user.email} {self.month:%Y-%m}"


class SavingsGoal(models.Model):
    """Money the user is putting aside for something (a trip, a deposit): a
    target, an optional date, and what's saved so far."""
    user        = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="savings_goals")
    name        = models.CharField(max_length=60)
    target      = models.DecimalField(max_digits=12, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))])
    saved       = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"),
                                      validators=[MinValueValidator(Decimal("0.00"))])
    target_date = models.DateField(null=True, blank=True)
    created_at  = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["target_date", "created_at"]

    def __str__(self):
        return f"{self.user.email}: {self.name}"


# My day (working week, time goals, day plans): kept in their own file.
from .day_models import DayPlan, DayProfile, DayTask, Slot, SmokeLog, TimeGoal, WorkWeek  # noqa: E402,F401
from .doc_models import Document  # noqa: E402,F401
from .access import EmailPrefs, PageAccess  # noqa: E402,F401
from .citizen_models import Activity, Address, CitizenProfile, Stay, TravelDoc, Trip  # noqa: E402,F401
from .usage_plan import CardStrategy, UsageTarget  # noqa: E402,F401
from .extra_paid import ExtraPayment, StatementCheck  # noqa: E402,F401
from .credit import CreditScore  # noqa: E402,F401
from .widget import WidgetKey  # noqa: E402,F401
from .well import WellCheckin, WellDay, WellPlan  # noqa: E402,F401
from .funds import FundPrices, WatchFund  # noqa: E402,F401


class ExchangeRate(models.Model):
    """The last known rate for a currency (units per 1 CAD): the one the user's
    app sent (user set) or the server fetched (user empty). Every part of the
    app reads rates through fx.current_rates, so they all agree."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, null=True, blank=True,
                             related_name="exchange_rates")
    code = models.CharField(max_length=3)
    per_cad = models.DecimalField(max_digits=14, decimal_places=6)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [("user", "code")]

    def __str__(self):
        return f"1 CAD = {self.per_cad} {self.code}"


class RupeePaymentSent(models.Model):
    """A rupee payment the user has sent home for a month (Transfers to India card)."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="rupee_payments_sent")
    month = models.CharField(max_length=7)                  # YYYY-MM it was due in
    label = models.CharField(max_length=200)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    sent_on = models.DateField()

    class Meta:
        unique_together = [("user", "month", "label")]

    def __str__(self):
        return f"{self.label} {self.month} sent {self.sent_on}"


class MonthChange(models.Model):
    """A change to one month of the Planner, picked to cover a month that runs short
    (financial_planner/shortfall.py): pay only the card minimums, pause the deposits
    into the emergency fund accounts, or pay a bill on a later day. Only that month
    changes; deleting the row puts the month back."""

    KINDS = [("cards_minimum", "Pay only the card minimums"), ("pause_fund", "Pause the emergency fund deposits"),
             ("move_bill", "Pay a bill on a later day")]
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="month_changes")
    year = models.PositiveSmallIntegerField()
    month = models.PositiveSmallIntegerField()
    kind = models.CharField(max_length=20, choices=KINDS)
    recurring_item = models.ForeignKey(RecurringItem, on_delete=models.CASCADE, null=True, blank=True, related_name="+")
    day = models.PositiveSmallIntegerField(null=True, blank=True)       # move_bill: the new day
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["year", "month", "id"]

    def __str__(self):
        return f"{self.year}-{self.month:02d} {self.kind}"


class HomeAccount(models.Model):
    """A bank account back home (India), in its own currency. Money comes in from
    the transfers sent from Canada and the RDs, FDs and chits that pay out into it;
    the rupee payments (RDs, chits, insurance, loans, the Indian card) go out.
    The overdraft (OD) lets it go below zero up to od_limit, at od_rate a year.
    Used by the Forecast (financial_planner/forecast.py)."""

    TRANSFER_CHOICES = [("match", "Send what the rupee payments need each month"),
                        ("fixed", "Send a fixed amount each month")]
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="home_accounts")
    name = models.CharField(max_length=100, default="India account")
    currency = models.CharField(max_length=3, default="INR")
    balance = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))   # negative: using the OD
    balance_date = models.DateField(null=True, blank=True)
    od_limit = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    od_rate = models.DecimalField(max_digits=6, decimal_places=3, default=Decimal("0.000"))   # % a year
    transfer_mode = models.CharField(max_length=6, choices=TRANSFER_CHOICES, default="match")
    monthly_transfer = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)  # fixed, in its currency
    od_used = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))   # drawn from the OD now
    # The RDs, FDs, chits and policies that pay out into this account (none picked: every one in its currency).
    investments = models.ManyToManyField("Investment", blank=True, related_name="home_accounts")
    deposits_picked = models.BooleanField(default=False)          # the user chose them (none ticked = none)
    ACCOUNT_TYPES = [("savings", "Savings"), ("nre", "NRE savings"), ("nro", "NRO savings"), ("current", "Current")]
    account_type = models.CharField(max_length=10, choices=ACCOUNT_TYPES, default="savings")
    min_balance = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))   # the bank's minimum
    # The FD the OD is taken against: when it matures the payout clears the OD and the OD closes.
    od_against = models.ForeignKey("Investment", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return f"{self.name} ({self.currency})"
from .pay_hours import HourlyPay, PayWeek  # noqa: E402,F401
