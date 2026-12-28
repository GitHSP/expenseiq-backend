# assistant/tools.py
#
# Tool schemas (Claude tool-use format) + the Python handlers that execute
# them. Handlers reuse the same models/serializers/services the rest of the
# app uses, so an action taken via chat behaves identically to the same
# action taken through the UI (same validation, same side effects).
#
# Since chat never references numeric IDs, lookups (a debt, an expense, a
# checklist item) are done by case-insensitive substring match on name/
# title/label. Zero or multiple matches return a plain-language message
# instead of guessing, so Claude can ask the user to be more specific.

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from expenses.models import Expense, Income
from expenses.serializers import ExpenseSerializer, IncomeSerializer
from financial_planner.models import Debt, EmergencyFund, MonthlyPlan, ChecklistItem, RecurringItem
from financial_planner.serializers import (
    DebtSerializer, EmergencyFundSerializer, ChecklistItemSerializer, MonthlyPlanSerializer,
    RecurringItemSerializer,
)
from financial_planner.services import (
    toggle_checklist_item as _toggle_checklist_item,
    recalculate_avalanche_order,
    generate_checklist as _generate_checklist,
    rollover_month as _rollover_month,
    sync_current_month,
    delete_recurring_item as _delete_recurring_item,
    delete_debt as _delete_debt,
)

from .insights import THEMES, get_accounts_overview, search_transactions
from .advisor import get_alerts, monthly_review, plan_card_payments, plan_vs_actual
from .picture import get_whole_picture
from .personal import add_rule, delete_budget, delete_rule, forget, list_budgets, list_rules, remember, set_budget

EXPENSE_CATEGORIES = [c[0] for c in Expense.CATEGORIES]
INCOME_CATEGORIES = [c[0] for c in Income.CATEGORIES]
DEBT_TYPES = [c[0] for c in Debt.DEBT_TYPE_CHOICES]
CHECKLIST_CATEGORIES = [c[0] for c in ChecklistItem.CATEGORY_CHOICES]
RECURRING_CATEGORIES = [c[0] for c in RecurringItem.CATEGORY_CHOICES]


# ─────────────────────────────────────────────
# Small helpers
# ─────────────────────────────────────────────

def _to_decimal(value, field="amount"):
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"'{value}' is not a valid number for {field}.")


def _parse_date(value):
    if not value:
        return date.today()
    try:
        return datetime.strptime(str(value), "%Y-%m-%d").date()
    except ValueError:
        return date.today()


def _find_one(queryset, field_name, query_value, kind_label):
    """Case-insensitive substring lookup. Returns (instance, None) on a
    single match, or (None, message) on zero/multiple matches."""
    matches = list(queryset.filter(**{f"{field_name}__icontains": query_value}))
    if not matches:
        return None, f"No {kind_label} found matching '{query_value}'."
    # "RD" matches "RD" and "Wealthsimple RD": the exact name wins.
    exact = [m for m in matches if str(getattr(m, field_name)).strip().lower() == str(query_value).strip().lower()]
    if len(exact) == 1:
        return exact[0], None
    if len(matches) > 1:
        names = ", ".join(str(getattr(m, field_name)) for m in matches[:8])
        return None, (
            f"Found {len(matches)} {kind_label}s matching '{query_value}': {names}. "
            "Please be more specific."
        )
    return matches[0], None


# ─────────────────────────────────────────────
# Handlers
# ─────────────────────────────────────────────

def get_upcoming_payments(user, **kwargs):
    from financial_planner.day_views import local_now
    today = local_now(user).date()
    plan = MonthlyPlan.objects.filter(user=user, year=today.year, month=today.month).first()
    if not plan:
        return {"ok": False, "message": "No monthly plan found for this month."}

    from financial_planner.paydates import due_date, pay_by
    # Every payment this month, paid or not (overdue ones too): the Planner's
    # amount is the plan; a card's bank minimum is shown beside it.
    items_data = []
    for item in plan.checklist_items.select_related("linked_debt").order_by("due_day", "id"):
        by = pay_by(item.category, plan.year, plan.month, item.due_day) if item.due_day else None
        due = due_date(plan.year, plan.month, item.due_day) if item.due_day else None
        items_data.append({
            "label": item.label,
            "amount": str(item.amount) if item.amount is not None else None,
            "category": item.category,
            "due_day": item.due_day,
            "due_date": due.isoformat() if due else None,
            "better_to_pay_by": by.isoformat() if by and item.category in ("debt_min", "debt_extra") else None,
            "paid": item.is_completed,
            "paid_amount": str(item.paid_amount) if item.paid_amount is not None else None,
            "overdue": bool(not item.is_completed and due and due < today),
            "linked_debt": item.linked_debt.name if item.linked_debt else None,
            "bank_minimum": str(item.linked_debt.minimum_payment) if item.linked_debt else None,
        })

    return {
        "ok": True,
        "month": f"{today.year}-{today.month:02d}",
        "upcoming_payments": items_data,
        "note": "This month's Planner payments, paid and unpaid. 'amount' is what the plan says to pay; "
                "'bank_minimum' is only the least the bank accepts.",
    }

def get_financial_summary(user, **kwargs):
    from .advisor import _latest_full_month, _month_figures, _prev_month
    today = date.today()
    month_expenses = Expense.objects.filter(user=user, date__year=today.year, date__month=today.month)
    month_income = Income.objects.filter(user=user, date__year=today.year, date__month=today.month)
    total_expenses = sum((e.amount for e in month_expenses), Decimal("0.00"))
    from expenses.rules import is_shared, shared_matchers
    shared = shared_matchers(user)
    # Roommates' shares of the bills aren't income (they lower spending).
    shared_in = sum((i.amount for i in month_income if shared and is_shared(f"{i.title} {i.notes}", shared)), Decimal("0.00"))
    total_income = sum((i.amount for i in month_income), Decimal("0.00")) - shared_in
    total_expenses -= shared_in

    # Actual money in/out comes from the uploaded statements.
    actual = None
    from expenses.models import StatementTransaction
    if StatementTransaction.objects.filter(user=user).exists():
        ym = _latest_full_month(user)
        actual = {}
        for key in (ym, _prev_month(ym)):
            f = _month_figures(user, key)
            actual[key] = {"income": str(f["income"]), "spent": str(f["spent"]),
                           "saved": str(f["income"] - f["spent"]), "interest": str(f["interest"])}
    from financial_planner.models import RecurringItem
    planned = RecurringItem.objects.filter(user=user, is_active=True)

    debts = Debt.objects.filter(user=user, is_active=True).order_by("avalanche_order")
    debts_data = [
        {
            "name": d.name,
            "balance": str(d.current_balance),
            "apr": str(d.annual_interest_rate),
            "minimum_payment": str(d.minimum_payment),
            "avalanche_order": d.avalanche_order,
            # A debt kept in another currency (an education loan in INR): its own amounts.
            **({"kept_in": d.original_currency,
                f"balance_in_{d.original_currency}": str(d.original_current_balance),
                f"minimum_in_{d.original_currency}": str(d.original_minimum_payment)}
               if d.original_currency and d.original_current_balance is not None else {}),
        }
        for d in debts
    ]
    total_debt = sum((d.current_balance for d in debts), Decimal("0.00"))

    from financial_planner.investments import emergency_fund
    fund, linked = emergency_fund(user)
    fund_data = {
        "current_balance": str(fund.current_balance),
        "target_amount": str(fund.target_amount),
        "is_funded": fund.is_funded,
        "made_up_of": [l["name"] for l in linked] or None,
    } if fund else None

    plan = MonthlyPlan.objects.filter(user=user, year=today.year, month=today.month).first()
    if plan:
        # The plan's own totals: biweekly pay counted per payday, a recurring
        # payment linked to a debt counted once (as that debt's payment).
        planned_totals = {"income": str(plan.total_income), "payments": str(plan.total_fixed_expenses),
                          "debt_payments": str(plan.total_debt_payments),
                          "savings": str(plan.emergency_fund_contribution),
                          "extra_to_top_debt": str(plan.surplus_to_avalanche)}
    else:
        planned_totals = {
            "income": str(sum((r.amount for r in planned if r.category == "income"), Decimal("0.00"))),
            "payments": str(sum((r.amount for r in planned if r.category != "income"), Decimal("0.00"))),
        }
    if plan:
        items = plan.checklist_items.all()
        checklist_data = {
            "total_items": items.count(),
            "completed": items.filter(is_completed=True).count(),
        }
    else:
        checklist_data = None

    return {
        "ok": True,
        "actual_from_statements": actual or "No statements uploaded yet.",
        "planned_monthly_from_planner": {
            **planned_totals,
            "note": "Rough amounts the user set in Planner — a plan, not what actually happened.",
        },
        "month": f"{today.year}-{today.month:02d}",
        "entered_in_app_this_month": {"expenses": str(total_expenses), "income": str(total_income),
                                      "shared_by_roommates": str(shared_in),
                                      "note": "Only entries added in Glacier this month; the statements are the real record."},
        "active_debts": debts_data,
        "total_debt_balance": str(total_debt),
        "emergency_fund": fund_data,
        "current_month_checklist": checklist_data,
        "new_card_statements_vs_planner": _statement_checks(user, today),
    }


def _statement_checks(user, today):
    """Each card's newest statement against the Planner's expected balance."""
    from financial_planner.extra_paid import recent_checks
    rows = recent_checks(user, today)
    return {"cards": rows, "note": ("When a card statement came in lower than the Planner expected, the text says why "
                                    "(paid over the plan, spending). Mention it warmly when it's relevant: it's money "
                                    "the user already put to work. expected = the last statement, less the planned payments, plus a month's "
                                    "interest. When a card is higher, purchases, interest and fees "
                                    "say what went on it; change is how the card's own balance moved since its last "
                                    "statement (above 0: it went up even after the payment).")} if rows else None


def list_expenses(user, category=None, date_from=None, date_to=None, limit=10, **kwargs):
    qs = Expense.objects.filter(user=user)
    if category:
        qs = qs.filter(category__icontains=category)
    if date_from:
        qs = qs.filter(date__gte=_parse_date(date_from))
    if date_to:
        qs = qs.filter(date__lte=_parse_date(date_to))

    try:
        limit = min(int(limit or 10), 50)
    except (TypeError, ValueError):
        limit = 10

    items = list(qs[:limit])
    return {
        "ok": True,
        "count": len(items),
        "expenses": ExpenseSerializer(items, many=True).data,
    }


def add_expense(user, title, amount, category=None, date=None, notes="", **kwargs):
    try:
        amt = _to_decimal(amount)
    except ValueError as e:
        return {"ok": False, "message": str(e)}

    from expenses.statements_only import is_on
    cat = category if category in EXPENSE_CATEGORIES else "Other"
    # Following the statements: temporary until the statement arrives,
    # unless it's never on one (cash, abroad).
    pending = is_on(user) and not kwargs.get("not_on_statement")
    exp = Expense.objects.create(
        user=user, title=title, amount=amt, category=cat,
        date=_parse_date(date), notes=notes or "", pending=pending,
    )
    if pending:
        return {
            "ok": True,
            "message": f"Added expense '{exp.title}' — ${exp.amount} ({exp.category}) on {exp.date}, "
                       "temporary until the statement with it is uploaded.",
            "expense": ExpenseSerializer(exp).data,
        }
    return {
        "ok": True,
        "message": f"Added expense '{exp.title}' — ${exp.amount} ({exp.category}) on {exp.date}.",
        "expense": ExpenseSerializer(exp).data,
    }


def update_expense(user, title, amount=None, category=None, date=None, notes=None, **kwargs):
    expense, error = _find_one(Expense.objects.filter(user=user), "title", title, "expense")
    if error:
        return {"ok": False, "message": error}

    if amount is not None:
        try:
            expense.amount = _to_decimal(amount)
            expense.original_amount, expense.original_currency = None, ""   # now a CAD amount
        except ValueError as e:
            return {"ok": False, "message": str(e)}
    if category:
        expense.category = category if category in EXPENSE_CATEGORIES else expense.category
    if date:
        expense.date = _parse_date(date)
    if notes is not None:
        expense.notes = notes
    expense.save()

    return {
        "ok": True,
        "message": f"Updated expense '{expense.title}' — ${expense.amount} ({expense.category}) on {expense.date}.",
        "expense": ExpenseSerializer(expense).data,
    }


def delete_expense(user, title, **kwargs):
    expense, error = _find_one(Expense.objects.filter(user=user), "title", title, "expense")
    if error:
        return {"ok": False, "message": error}
    label = f"{expense.title} (${expense.amount})"
    expense.delete()
    return {"ok": True, "message": f"Deleted expense '{label}'."}



CONFIRM_WORDS = re.compile(r"\b(yes|yep|yeah|confirm(ed)?|go ahead|do it|ok(ay)?|sure|proceed)\b", re.IGNORECASE)


def delete_transactions(user, date_from, date_to, kind="both", category=None,
                        confirm=False, expected_count=None, _ctx=None, **kwargs):
    """
    Two-step bulk delete. Without confirm it only reports what would be
    deleted. With confirm=True it deletes — but only when the user's latest
    message actually confirms, the preview wasn't made in this same reply,
    and the count still matches what the user was shown.
    """
    from expenses.bulk import bulk_delete, summarise

    start, end = _parse_date(date_from), _parse_date(date_to)
    if start > end:
        return {"ok": False, "message": "date_from must be on or before date_to."}
    kinds = ["expense", "income"] if kind == "both" else [kind]
    if any(k not in ("expense", "income") for k in kinds):
        return {"ok": False, "message": "kind must be expense, income or both."}

    querysets = {}
    for k in kinds:
        model = Expense if k == "expense" else Income
        qs = model.objects.filter(user=user, date__range=(start, end))
        if category:
            qs = qs.filter(category__icontains=category)
        querysets[k] = qs
    summary = {k: summarise(qs) for k, qs in querysets.items()}
    total_count = sum(c for c, _ in summary.values())
    described = ", ".join(
        f"{c} {'expense' if k == 'expense' else 'income'} entr{'y' if c == 1 else 'ies'} totalling ${t}"
        for k, (c, t) in summary.items()
    )
    ctx = _ctx or {}

    if not confirm:
        ctx.setdefault("previewed", set()).add("delete_transactions")
        return {
            "ok": True,
            "needs_confirmation": True,
            "count": total_count,
            "message": (
                f"Nothing deleted yet. Between {start} and {end} there are {described}. "
                "Tell the user exactly this and ask them to confirm; only call again with "
                f"confirm=true and expected_count={total_count} after they say yes."
            ) if total_count else f"There's nothing to delete between {start} and {end}.",
        }

    # The user must have been shown this exact count in the previous reply
    # and answered yes in their latest message. (Re-checking the numbers in
    # the same reply is fine; approving it on the user's behalf isn't.)
    if not CONFIRM_WORDS.search(ctx.get("last_user_message", "")):
        return {"ok": False, "message": "Not deleted: the user hasn't confirmed. Ask them to confirm first."}
    shown = ctx.get("previous_assistant_message", "")
    if expected_count is None or not any(
        re.search(rf"(?<!\d)(?<!\d,){re.escape(form)}(?!\d)(?!,\d)", shown)
        for form in (str(int(expected_count)), f"{int(expected_count):,}")   # "1234" or "1,234"
    ):
        return {"ok": False, "message": "Not deleted: the user hasn't been shown this count yet. Show them the preview numbers and ask them to confirm."}
    if expected_count is None or int(expected_count) != total_count:
        return {"ok": False, "message": f"Not deleted: there are now {total_count} matching entries, not {expected_count}. Show the user the new numbers and ask again."}

    label = f"{start} to {end}"
    done = {k: bulk_delete(user, k, qs, label) for k, qs in querysets.items()}
    deleted = ", ".join(
        f"{c} {'expense' if k == 'expense' else 'income'} entr{'y' if c == 1 else 'ies'} (${t})"
        for k, (c, t) in done.items()
    )
    return {"ok": True, "deleted": sum(c for c, _ in done.values()), "message": f"Deleted {deleted} dated {start} to {end}."}

def add_income(user, title, amount, category=None, date=None, notes="", **kwargs):
    try:
        amt = _to_decimal(amount)
    except ValueError as e:
        return {"ok": False, "message": str(e)}

    cat = category if category in INCOME_CATEGORIES else "Other"
    inc = Income.objects.create(
        user=user, title=title, amount=amt, category=cat,
        date=_parse_date(date), notes=notes or "",
    )
    return {
        "ok": True,
        "message": f"Added income '{inc.title}' — ${inc.amount} ({inc.category}) on {inc.date}.",
        "income": IncomeSerializer(inc).data,
    }


def add_debt(user, name, debt_type=None, current_balance=0, annual_interest_rate=0,
             minimum_payment=0, credit_limit=None, due_day=None, notes="", **kwargs):
    try:
        balance = _to_decimal(current_balance, "current_balance")
        apr = _to_decimal(annual_interest_rate, "annual_interest_rate")
        min_pay = _to_decimal(minimum_payment, "minimum_payment")
        limit = _to_decimal(credit_limit, "credit_limit") if credit_limit not in (None, "") else None
    except ValueError as e:
        return {"ok": False, "message": str(e)}

    dtype = debt_type if debt_type in DEBT_TYPES else "credit_card"

    if Debt.objects.filter(user=user, name__iexact=name).exists():
        return {"ok": False, "message": f"A debt named '{name}' already exists. Use update_debt instead."}

    debt = Debt.objects.create(
        user=user, name=name, debt_type=dtype,
        current_balance=balance, annual_interest_rate=apr,
        minimum_payment=min_pay, credit_limit=limit,
        due_day=due_day, notes=notes or "",
    )
    recalculate_avalanche_order(user)
    sync_current_month(user)
    debt.refresh_from_db()

    return {
        "ok": True,
        "message": f"Added debt '{debt.name}' — ${debt.current_balance} at {debt.annual_interest_rate}% APR.",
        "debt": DebtSerializer(debt).data,
    }


def update_debt(user, name, current_balance=None, annual_interest_rate=None,
                 minimum_payment=None, credit_limit=None, due_day=None,
                 is_active=None, notes=None, currency=None, cad_per_unit=None, **kwargs):
    debt, error = _find_one(Debt.objects.filter(user=user), "name", name, "debt")
    if error:
        return {"ok": False, "message": error}

    # Amounts in another currency (an education loan in INR): kept as typed, and
    # converted to CAD with the debt's own rate (its stored INR and CAD balances),
    # or the rate the user gives. Never a guessed rate.
    cur = str(currency or "").upper().strip()
    shown = ""
    if cur and cur != "CAD":
        if len(cur) != 3 or not cur.isalpha():
            return {"ok": False, "message": f"'{currency}' isn't a currency code like INR."}
        if cad_per_unit is not None:
            try:
                per = _to_decimal(cad_per_unit, "cad_per_unit")
            except ValueError as e:
                return {"ok": False, "message": str(e)}
        elif (debt.original_currency == cur and debt.original_current_balance
              and debt.current_balance):
            per = Decimal(debt.current_balance) / Decimal(debt.original_current_balance)
        else:
            return {"ok": False, "needs_rate": True, "message": (
                f"{debt.name} isn't kept in {cur} yet, so I need the rate: how many CAD is 1 {cur}? "
                "(Your bank app or the currency box on Home shows it.)")}
        if per <= 0:
            return {"ok": False, "message": "The rate must be more than 0."}
        try:
            given = {f: _to_decimal(v, f) for f, v in (("current_balance", current_balance),
                     ("minimum_payment", minimum_payment), ("credit_limit", credit_limit)) if v is not None}
        except ValueError as e:
            return {"ok": False, "message": str(e)}
        if not given:
            return {"ok": False, "message": f"Give the amount in {cur} to change."}
        for f, v in given.items():
            setattr(debt, f"original_{f}", v.quantize(Decimal("0.01")))
            setattr(debt, f, (v * per).quantize(Decimal("0.01")))
        debt.original_currency = cur
        debt._originals_given = True
        shown = "; ".join(f"{f.replace('_', ' ')} {cur} {v:,.2f} (≈ ${v * per:,.2f} CAD)" for f, v in given.items())
        current_balance = minimum_payment = credit_limit = None     # done above

    try:
        if current_balance is not None:
            debt.current_balance = _to_decimal(current_balance, "current_balance")
        if annual_interest_rate is not None:
            debt.annual_interest_rate = _to_decimal(annual_interest_rate, "annual_interest_rate")
        if minimum_payment is not None:
            debt.minimum_payment = _to_decimal(minimum_payment, "minimum_payment")
        if credit_limit is not None:
            debt.credit_limit = _to_decimal(credit_limit, "credit_limit")
    except ValueError as e:
        return {"ok": False, "message": str(e)}

    if due_day is not None:
        debt.due_day = due_day
    if is_active is not None:
        debt.is_active = bool(is_active)
        if debt.is_active:
            debt.paid_off_date = None
    if notes is not None:
        debt.notes = notes

    debt.save()
    recalculate_avalanche_order(user)
    sync_current_month(user)
    debt.refresh_from_db()

    return {
        "ok": True,
        "message": (f"Updated debt '{debt.name}': {shown}." if shown
                    else f"Updated debt '{debt.name}' — balance now ${debt.current_balance}."),
        "debt": DebtSerializer(debt).data,
    }


def delete_debt(user, name, **kwargs):
    debt, error = _find_one(Debt.objects.filter(user=user), "name", name, "debt")
    if error:
        return {"ok": False, "message": error}
    label = debt.name
    _delete_debt(debt)
    return {"ok": True, "message": f"Deleted debt '{label}'."}


def list_recurring_payments(user, **kwargs):
    items = RecurringItem.objects.filter(user=user)
    return {
        "ok": True,
        "recurring_payments": RecurringItemSerializer(items, many=True).data,
    }


def _in_currency(user, amount, currency):
    """(CAD amount, original amount, original currency) for an amount typed in `currency`.
    Raises ValueError when there's no rate for it."""
    amt = _to_decimal(amount)
    code = (currency or "CAD").upper().strip()
    if code == "CAD":
        return amt, None, ""
    from financial_planner.fx import current_rates
    rate = current_rates(user).get(code)
    if not rate:
        raise ValueError(f"No exchange rate for {code} right now, so it can't be saved in {code}.")
    return (amt / Decimal(str(rate))).quantize(Decimal("0.01")), amt, code


def add_recurring_payment(user, label, amount, due_day=None, category="fixed_expense",
                          is_auto_debit=False, notes="", frequency="monthly", anchor_date=None, ends_on=None,
                          currency="CAD", **kwargs):
    try:
        amt, original, code = _in_currency(user, amount, currency)
    except ValueError as e:
        return {"ok": False, "message": str(e)}
    ends = None
    if ends_on:
        try:
            ends = datetime.strptime(str(ends_on)[:10], "%Y-%m-%d").date()
        except ValueError:
            return {"ok": False, "message": "ends_on must be a date like 2027-02-13."}
    if frequency not in ("monthly", "biweekly", "weekly", "varies"):
        frequency = "monthly"
    anchor = None
    if frequency in ("weekly", "biweekly"):
        try:
            anchor = datetime.strptime(str(anchor_date), "%Y-%m-%d").date()
        except (TypeError, ValueError):
            return {"ok": False, "message": "For weekly or every-2-weeks pay, ask for one recent payday (YYYY-MM-DD)."}
    if RecurringItem.objects.filter(user=user, label__iexact=label).exists():
        return {"ok": False, "message": f"A recurring payment named '{label}' already exists. Use update_recurring_payment instead."}

    item = RecurringItem.objects.create(
        user=user, label=label, amount=amt, due_day=due_day,
        category=category if category in RECURRING_CATEGORIES else "fixed_expense",
        is_auto_debit=bool(is_auto_debit), notes=notes or "", frequency=frequency, anchor_date=anchor, ends_on=ends,
        original_amount=original, original_currency=code,
    )
    sync_current_month(user)
    how = {"monthly": "every month", "biweekly": "every 2 weeks", "weekly": "every week",
           "varies": "a month (estimate; it varies)"}[frequency]
    return {
        "ok": True,
        "message": f"Added recurring {'income' if item.category == 'income' else 'payment'} '{item.label}' — ${item.amount} {how}.",
        "recurring_payment": RecurringItemSerializer(item).data,
    }


def update_recurring_payment(user, label, new_label=None, amount=None, due_day=None,
                             category=None, is_auto_debit=None, is_active=None,
                             notes=None, ends_on=None, currency=None, **kwargs):
    item, error = _find_one(RecurringItem.objects.filter(user=user), "label", label, "recurring payment")
    if error:
        return {"ok": False, "message": error}

    try:
        if amount is not None or currency:
            # In the currency given (or the one it was in); CAD clears the original.
            code = currency or item.original_currency or "CAD"
            typed = amount if amount is not None else (item.original_amount if item.original_currency == code.upper()
                                                       else item.amount if code.upper() == "CAD" else None)
            if typed is None:
                raise ValueError(f"Give the amount in {code.upper()}.")
            item.amount, item.original_amount, item.original_currency = _in_currency(user, typed, code)
    except ValueError as e:
        return {"ok": False, "message": str(e)}
    if new_label:
        item.label = new_label
    if due_day is not None:
        item.due_day = due_day
    if category in RECURRING_CATEGORIES:
        item.category = category
    if is_auto_debit is not None:
        item.is_auto_debit = bool(is_auto_debit)
    if is_active is not None:
        item.is_active = bool(is_active)
    if notes is not None:
        item.notes = notes
    if ends_on is not None:
        if ends_on in ("", "none", "never"):
            item.ends_on = None
        else:
            try:
                item.ends_on = datetime.strptime(str(ends_on)[:10], "%Y-%m-%d").date()
            except ValueError:
                return {"ok": False, "message": "ends_on must be a date like 2027-02-13, or 'never'."}
    item.save()
    sync_current_month(user)
    from financial_planner.services import recurring_end
    last = recurring_end(item)

    return {
        "ok": True,
        "message": (f"Updated recurring payment '{item.label}' — "
                    + (f"{item.original_currency} {item.original_amount:,} (≈ ${item.amount})" if item.original_currency else f"${item.amount}")
                    + f"{'' if item.is_active else ' (paused)'}"
                    + (f"; last payment {last:%b} {last.day}, {last.year}." if last else ".")),
        "recurring_payment": RecurringItemSerializer(item).data,
    }


def delete_recurring_payment(user, label, **kwargs):
    item, error = _find_one(RecurringItem.objects.filter(user=user), "label", label, "recurring payment")
    if error:
        return {"ok": False, "message": error}
    item_label = item.label
    _delete_recurring_item(item)
    return {"ok": True, "message": f"Deleted recurring payment '{item_label}'."}


def update_emergency_fund(user, current_balance=None, add_amount=None,
                           target_amount=None, monthly_contribution=None, link=None, unlink=None,
                           bonus_limit=None, bonus_all=False, **kwargs):
    from financial_planner.investments import emergency_fund
    from financial_planner.models import Investment
    changed = []
    for names, on in ((link, True), (unlink, False)):
        for name in ([names] if isinstance(names, str) else (names or [])):
            inv, error = _find_one(Investment.objects.filter(user=user, is_active=True, kind__in=("rd", "fd", "portfolio")),
                                   "name", name, "RD, FD or investment account")
            if error:
                return {"ok": False, "message": error}
            inv.in_emergency_fund = on
            inv.save(update_fields=["in_emergency_fund", "updated_at"])
            changed.append(inv.name)
    if changed:
        sync_current_month(user)
    EmergencyFund.objects.get_or_create(user=user)
    fund, linked = emergency_fund(user)
    if linked and (current_balance is not None or add_amount is not None or monthly_contribution is not None):
        return {"ok": False, "message": ("The emergency fund is made up of " + ", ".join(l["name"] for l in linked)
                                         + ": its balance and monthly amount come from them. Unlink them to set it by hand.")}

    try:
        if add_amount is not None:
            fund.current_balance = max(
                Decimal("0.00"), fund.current_balance + _to_decimal(add_amount, "add_amount")
            )
        elif current_balance is not None:
            fund.current_balance = _to_decimal(current_balance, "current_balance")
        if target_amount is not None:
            fund.target_amount = _to_decimal(target_amount, "target_amount")
        if monthly_contribution is not None:
            fund.monthly_contribution = _to_decimal(monthly_contribution, "monthly_contribution")
        if bonus_all:
            fund.bonus_limit = None
        elif bonus_limit is not None:
            limit = _to_decimal(bonus_limit, "bonus_limit")
            if limit < 0:
                return {"ok": False, "message": "The amount from each bonus paycheque can't be below zero."}
            fund.bonus_limit = limit
    except ValueError as e:
        return {"ok": False, "message": str(e)}

    fund.save()
    bonus_note = ""
    if bonus_all or bonus_limit is not None:
        sync_current_month(user)
        bonus_note = (" Each bonus paycheque goes to it in full, as far as the month allows." if fund.bonus_limit is None else
                      f" At most ${fund.bonus_limit} of each bonus paycheque goes to it; the rest stays in the bank.")

    fund, linked = emergency_fund(user)
    return {
        "ok": True,
        "message": f"Emergency fund is now ${fund.current_balance} of ${fund.target_amount}." + bonus_note
                   + (f" Made up of: {', '.join(l['name'] for l in linked)}." if linked else ""),
        "emergency_fund": EmergencyFundSerializer(fund).data,
        "linked": linked,
    }


def add_checklist_item(user, label, amount=None, category="fixed_expense",
                        due_day=None, debt_name=None, **kwargs):
    today = date.today()
    plan, _ = MonthlyPlan.objects.get_or_create(user=user, year=today.year, month=today.month)

    cat = category if category in CHECKLIST_CATEGORIES else "fixed_expense"

    linked_debt = None
    if debt_name:
        linked_debt, error = _find_one(Debt.objects.filter(user=user), "name", debt_name, "debt")
        if error:
            return {"ok": False, "message": error}

    try:
        amt = _to_decimal(amount, "amount") if amount not in (None, "") else None
    except ValueError as e:
        return {"ok": False, "message": str(e)}

    item = ChecklistItem.objects.create(
        monthly_plan=plan, label=label, amount=amt, due_day=due_day,
        category=cat, linked_debt=linked_debt,
        sort_order=plan.checklist_items.count() + 1,
    )

    return {
        "ok": True,
        "message": f"Added checklist item '{item.label}'.",
        "item": ChecklistItemSerializer(item).data,
    }


def toggle_checklist_item(user, label, balance_already_updated=False, month=None, **kwargs):
    today = date.today()
    year, mon = today.year, today.month
    if month:
        try:
            year, mon = (int(x) for x in str(month)[:7].split("-"))
            if not 1 <= mon <= 12:
                raise ValueError
        except ValueError:
            return {"ok": False, "message": "month must look like 2026-10."}
        if (year, mon) > (today.year, today.month):
            return {"ok": False, "message": "Only this month or an earlier one can be ticked."}
    past = (year, mon) < (today.year, today.month)
    plan = MonthlyPlan.objects.filter(user=user, year=year, month=mon).first()
    if not plan:
        return {"ok": False, "message": (f"No checklist for {year}-{mon:02d}." if past else
                                         "No checklist exists for this month yet. Try generate_checklist first.")}
    # An earlier month: balances have moved on since, so ticking it doesn't change them.
    if past:
        balance_already_updated = True

    item, error = _find_one(plan.checklist_items.all(), "label", label, "checklist item")
    if error:
        return {"ok": False, "message": error}

    # Paid, and the card's balance was already set to after it: don't take it off again.
    item, debt, fund = _toggle_checklist_item(item, adjust=not balance_already_updated)
    if item.is_completed and balance_already_updated:
        item.balance_adjusted = True               # the balance already shows it: nothing more comes off
        item.save(update_fields=["balance_adjusted"])
    state = "completed" if item.is_completed else "un-completed"

    return {
        "ok": True,
        "message": f"Marked '{item.label}' as {state}" + (f" in {year}-{mon:02d} (balances not changed)." if past else "."),
        "item": ChecklistItemSerializer(item).data,
        "debt_updated": DebtSerializer(debt).data if debt else None,
        "fund_updated": EmergencyFundSerializer(fund).data if fund else None,
    }


def delete_checklist_item(user, label, **kwargs):
    today = date.today()
    plan = MonthlyPlan.objects.filter(user=user, year=today.year, month=today.month).first()
    if not plan:
        return {"ok": False, "message": "No checklist exists for this month yet."}

    item, error = _find_one(plan.checklist_items.all(), "label", label, "checklist item")
    if error:
        return {"ok": False, "message": error}

    item_label = item.label
    item.delete()
    return {"ok": True, "message": f"Deleted checklist item '{item_label}'."}


def generate_checklist(user, **kwargs):
    try:
        plan, created_items, top_debt = _generate_checklist(user)
    except ValueError as e:
        return {"ok": False, "message": str(e)}

    return {
        "ok": True,
        "message": f"Generated {len(created_items)} checklist items for {plan.year}-{plan.month:02d}.",
        "items": ChecklistItemSerializer(created_items, many=True).data,
    }


def rollover_month(user, **kwargs):
    try:
        new_plan, debts = _rollover_month(user)
    except ValueError as e:
        return {"ok": False, "message": str(e)}

    return {
        "ok": True,
        "message": f"Rolled over to {new_plan.year}-{new_plan.month:02d}.",
        "plan": MonthlyPlanSerializer(new_plan).data,
    }


RATE_CURRENCIES = ("USD", "GBP", "EUR", "AUD", "INR", "AED")


def _server_rates(user=None):
    """The app's shared rates (CAD base): the same ones every page uses, or None."""
    from financial_planner.fx import current_rates
    rates = current_rates(user)
    return rates if len(rates) > 1 else None


def get_exchange_rates(user, currencies=None, amount=None, from_currency=None, to_currency=None, _ctx=None, **kwargs):
    """Today's exchange rates, the same ones the app shows (sent with the chat
    from the app), or fetched by the server if the app didn't send any."""
    ctx = _ctx or {}
    rates, source = ctx.get("rates"), "the app's live rates"
    if not rates:
        rates, source = _server_rates(user), "the app's saved rates"
    if not rates:
        return {"ok": False, "message": "Couldn't get exchange rates right now. Ask the user to open "
                                         "Home in the app (it loads today's rates) and try again."}
    wanted = [c.upper() for c in (currencies or []) if isinstance(c, str)] or list(RATE_CURRENCIES)
    out = []
    for c in wanted:
        r = rates.get(c)
        if r:
            out.append({"currency": c, "per_1_cad": round(r, 4), "cad_per_1": round(1 / r, 6)})
    result = {"ok": True, "base": "CAD", "source": source, "as_of": ctx.get("rates_time") or "today", "rates": out}
    if amount is not None and from_currency and to_currency:
        f, t = from_currency.upper(), to_currency.upper()
        rf, rt = (1.0 if f == "CAD" else rates.get(f)), (1.0 if t == "CAD" else rates.get(t))
        if not rf or not rt:
            return {**result, "ok": False, "message": f"No rate for {f if not rf else t}."}
        value = Decimal(str(amount)) / Decimal(str(rf)) * Decimal(str(rt))
        result["converted"] = {"amount": float(amount), "from": f, "to": t,
                               "result": float(value.quantize(Decimal("0.01")))}
    return result


def calculate(user, expression, **kwargs):
    """Exact arithmetic for the assistant: + - * / and brackets on plain numbers.
    Its result counts as a verified amount, so totals and differences are allowed."""
    import ast
    import operator
    ops = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}
    text = str(expression or "").replace(",", "").replace("$", "").strip()
    if not text or len(text) > 400:
        return {"ok": False, "message": "Give an expression like 107 + 250.50 - 30."}

    def ev(node):
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return Decimal(str(node.value))
        if isinstance(node, ast.BinOp) and type(node.op) in ops:
            left, right = ev(node.left), ev(node.right)
            if isinstance(node.op, ast.Div) and right == 0:
                raise ValueError("division by zero")
            return ops[type(node.op)](left, right)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            v = ev(node.operand)
            return -v if isinstance(node.op, ast.USub) else v
        raise ValueError("only numbers, + - * / and brackets")

    try:
        value = ev(ast.parse(text, mode="eval"))
    except (SyntaxError, ValueError, ArithmeticError) as e:
        return {"ok": False, "message": f"Couldn't calculate that: {e}."}
    if abs(value) > Decimal("1e12"):
        return {"ok": False, "message": "That number is too large."}
    return {"ok": True, "expression": text, "result": f"{value.quantize(Decimal('0.01')):.2f}"}


def plan_payoff(user, debts=None, by=None, monthly=None, extra=None, **kwargs):
    """Paying off chosen debts from their Planner balances (the same engine as
    Analytics > Your plan): what a month clears them by a date, or how long a
    given amount takes. Avalanche order, interest included, minimums kept."""
    from math import ceil
    from django.utils import timezone
    from financial_planner.investments import add_months
    from financial_planner.outlook import _debts, budget_for, simulate

    today = timezone.localdate()
    every = _debts(user)
    if not every:
        return {"ok": False, "message": "There are no debts with a balance in Planner."}
    chosen = every
    if debts:
        if isinstance(debts, str):
            debts = [debts]
        import re

        def tokens(text):          # "RBC Visa #2K" -> rbc, visa, 2k; "rbc2k" -> rbc, 2k
            return re.findall(r"[a-z]+|\d+[a-z]*", str(text).lower())

        chosen, problems = [], []
        for name in debts:
            words = [w for w in tokens(name) if w not in ("card", "the", "my", "and")]
            hits = [d for d in every if words and all(any(t == w if len(w) <= 2 else t.startswith(w) for t in tokens(d["name"])) for w in words)]
            if len(hits) == 1:
                if hits[0] not in chosen:
                    chosen.append(hits[0])
            else:
                problems.append(f"'{name}' matches {len(hits)} debts" if hits else f"no debt matches '{name}'")
        if problems:
            return {"ok": False, "message": "; ".join(problems) + ". Debts in Planner: " +
                    ", ".join(d["name"] for d in every) + "."}
    others = [d for d in every if d not in chosen]
    minimums = sum(d["pays"] for d in chosen)

    def money(v):
        return f"{v:.2f}"

    def describe(sim, budget):
        months = sim["months"]
        names = {d["id"]: d["name"] for d in chosen}
        return {
            "monthly": money(budget),
            "cleared_by": add_months(today, months - 1).strftime("%B %Y") if months else None,
            "months": months,
            "interest": money(sim["interest"]),
            "this_month": [{"debt": names[i], "pay": money(v)} for i, v in sim.get("first_pay", {}).items() if i in names],
            "each_cleared": [{"debt": names[i], "month": add_months(today, m - 1).strftime("%B %Y")}
                             for i, m in sorted(sim["finish"].items(), key=lambda kv: kv[1]) if i in names],
        }

    out = {
        "ok": True,
        "balances_from": "Planner",
        "debts": [{"name": d["name"], "balance": money(d["balance"]), "rate_pct": round(d["rate"] * 100, 2),
                   "minimum": money(d["pays"])} for d in chosen],
        "total_balance": money(sum(d["balance"] for d in chosen)),
        "minimums_of_these": money(minimums),
        "other_debts_minimums": money(sum(d["pays"] for d in others)),
        "other_debts": [d["name"] for d in others],
        "today": today.isoformat(),
    }
    if by:
        try:
            y, m = (int(x) for x in str(by)[:7].split("-"))
            months = (y - today.year) * 12 + m - today.month + 1      # counting this month's payment
        except (ValueError, TypeError):
            return {"ok": False, "message": "by must be a month like 2027-01."}
        if months < 1:
            return {"ok": False, "message": "That month has already passed."}
        need = max(budget_for(chosen, months), ceil(minimums))
        out["to_clear_by"] = {"month": f"{y}-{m:02d}", "payments": months,
                              **describe(simulate(chosen, budget=need, max_months=months, track=True), need),
                              "extra_over_minimums": money(need - minimums)}
    if monthly is not None or extra is not None:
        try:
            budget = float(monthly) if monthly is not None else minimums + float(extra)
        except (TypeError, ValueError):
            return {"ok": False, "message": "monthly and extra must be numbers."}
        if budget < minimums:
            out["with_amount"] = {"monthly": money(budget), "message": f"That's below these debts' minimums ({money(minimums)})."}
        else:
            out["with_amount"] = describe(simulate(chosen, budget=budget, track=True), budget)
    return out


def make_debt_plan(user, first, start=None, extra=None, steps=None, **kwargs):
    """A full debt plan in the user's own order (assistant/debt_plan.py), shown as a card."""
    from . import debt_plan
    p = debt_plan.build(user, first, start=start, extra=extra, steps=steps if isinstance(steps, list) else None)
    if not p["ok"]:
        return p
    return {**p, "summary": debt_plan.summary(p), "chart": {"kind": "debt_plan_card", "plan": p},
            "message": "The full plan (key numbers, the balance chart, each debt's payoff date, milestones, what each "
                       "extra amount would do) is shown as a card under your reply. Don't repeat the card's tables; "
                       "write the plan around it as the system prompt says."}


# ── Investments (insurance, chits, RDs, FDs) and savings goals ──

def _find_investment(queryset, name, label="investment"):
    """By its name, or by the Planner payment linked to it ("RD-Abroad" -> the RD it pays)."""
    inv, error = _find_one(queryset, "name", name, label)
    if inv:
        return inv, None
    linked = list(queryset.filter(recurring_item__label__icontains=name))
    exact = [i for i in linked if i.recurring_item.label.strip().lower() == str(name).strip().lower()]
    if len(exact) == 1 or len(linked) == 1:
        return (exact or linked)[0], None
    return None, error

def _investment_brief(inv):
    from financial_planner.investments import summarize
    s = summarize(inv)
    s.pop("expected", None)
    out = {"name": inv.name, "kind": inv.get_kind_display(), "provider": inv.provider, "currency": inv.currency,
           "started": inv.start_date.isoformat(), "payment": str(inv.payment), "frequency": inv.payment_frequency,
           "paid_by_planner_payment": inv.recurring_item.label if inv.recurring_item_id else None,
           "active": inv.is_active, "summary": s}
    if inv.kind == "portfolio":
        out["account_type"] = inv.get_account_type_display() if inv.account_type else None
        out["in_emergency_fund"] = inv.in_emergency_fund
        if inv.holdings:
            from financial_planner.funds import holdings_figures
            out["holdings"] = holdings_figures(inv.holdings, s.get("value_now"))
    if inv.kind == "insurance" and inv.plan:
        from financial_planner.policy_plan import build_plan
        p = build_plan(inv)
        if p:
            out["policy"] = {
                "cover": p["face"], "death_benefit": "cover plus fund" if p["death_benefit"] == "plus_fund" else "cover (level)",
                "riders": p["riders"], "age_now": p["age_now"], "policy_year": p["policy_year"],
                "paid_so_far": p["today"]["paid"], "fund": p["today"]["fund"], "fund_date": p["today"]["fund_date"],
                "if_cancelled_now": p["today"]["surrender_value"], "surrender_charge_now": p["today"]["surrender_charge"],
                "surrender_charges_end": p["today"]["surrender_free_from"],
                "pay_until_age": p["pay_until_age"], "total_premiums": p["total_to_pay"],
                "projections": [{"return_pct": pr["rate"], "fund_at_age": pr["at"], "runs_out_at_age": pr["lapse_age"]}
                                for pr in p["projections"]],
                "statement_years": [{k: y[k] for k in ("from", "to", "premiums", "charges", "growth", "return_pct", "fund_end")}
                                    for y in p["years"]],
            }
    return out


def plan_vacation(user, destination, start, end, travellers=1, ticket_per_person=None, daily_budget=None,
                  daily_currency=None, leave_out=None, unpaid=None, change_bills=None, extra_costs=None, **kwargs):
    """A trip's money plan: cost (tickets, spending there, extras), bills back home while
    away, the emergency fund accounts on the day they leave, citizenship days, suggestions."""
    from datetime import date as _date
    from financial_planner import vacation as trip
    try:
        s, e = _date.fromisoformat(str(start)), _date.fromisoformat(str(end))
    except ValueError:
        return {"ok": False, "message": "start and end must be dates (YYYY-MM-DD)."}
    p = trip.plan(user, destination, s, e, travellers=travellers or 1, ticket=ticket_per_person,
                  daily=daily_budget, daily_currency=daily_currency,
                  skip=leave_out if isinstance(leave_out, list) else ([leave_out] if leave_out else None),
                  unpaid=bool(unpaid if unpaid is not None else trip.unpaid_default(user)),
                  changes=[c for c in (change_bills or []) if isinstance(c, dict)],
                  extra_costs=[c for c in (extra_costs or []) if isinstance(c, dict)])
    if not p["ok"]:
        return p
    return {**p, "summary": trip.summary(p), "plan_text": trip.reply(p), "chart": trip.chart(p),
            "message": "The full plan (costs, bills at home, funding, citizenship, suggestions) is shown as a card "
                       "under your reply. Reply with the summary only; don't repeat the card's details."}


def show_chart(user, kind, month=None, months=None, days=None, category=None, text=None,
               debt=None, start=None, extra=None, **kwargs):
    """Draw one of the app's charts under the reply (assistant/charts.py builds it from
    the app's own figures). The data comes back too, so the reply can describe it."""
    from .charts import KINDS, build_chart
    if kind not in KINDS:
        return {"ok": False, "message": f"Unknown chart '{kind}'. Charts: {', '.join(KINDS)}."}
    params = {k: v for k, v in (("month", month), ("months", months), ("days", days),
                                ("category", category), ("text", text), ("debt", debt),
                                ("start", start), ("extra", extra)) if v}
    chart = build_chart(user, kind, **params)
    if chart is None:
        return {"ok": False, "message": "There isn't enough data for that chart yet."}
    return {"ok": True, "chart": chart, "message": "The chart is shown under your reply. Describe what it shows in a line "
                                                   "or two using its numbers; don't repeat the whole table."}


def get_emergency_fund(user, **kwargs):
    """The emergency fund as the Planner shows it: balance, target, what makes it up,
    the monthly amount and the date it's full by the plan's real deposit dates."""
    from financial_planner.investments import emergency_fund, fund_forecast
    fund, linked = emergency_fund(user)
    if fund is None:
        return {"ok": True, "message": "No emergency fund set up yet (Planner → Emergency fund)."}
    out = {"ok": True, "balance": str(fund.current_balance), "target": str(fund.target_amount),
           "still_needed": str(max(fund.target_amount - fund.current_balance, Decimal("0.00"))),
           "is_full": fund.is_funded, "monthly_average": str(fund.monthly_contribution),
           "made_up_of": linked or None,
           "most_from_each_bonus_paycheque": str(fund.bonus_limit) if fund.bonus_limit is not None else "all of it",
           "forecast": fund_forecast(user),
           "how_it_fills": ("The linked accounts' deposits on their real dates (every 2 weeks = 2 or 3 a month; "
                            "monthly_average is 26 a year / 12). In a month with a third main paycheque, the Planner "
                            "moves that bonus paycheque to the fund on its payday, after the month's own payments, "
                            "until the fund is full (at most most_from_each_bonus_paycheque; the user can change it with "
                            "update_emergency_fund bonus_limit, and the rest stays in the bank). It never moves more than the "
                            "bank can spare before the next payday (about $100 is left at the lowest point): "
                            "forecast.next_bonus has the next one's date, to_fund, kept and held_for_bills. forecast.date is when it's full that way; growth and interest "
                            "aren't counted.")}
    return out


def get_invest_room(user, **kwargs):
    """What can go to investing each month after the plan (Invest page)."""
    from financial_planner.invest_room import build_invest_room
    r = build_invest_room(user)
    return {"ok": True, **{k: (str(v) if isinstance(v, Decimal) else v) for k, v in r.items()},
            "how": ("safe_monthly is the lower of the Planner's next month left over and the statements' left over. "
                    "Only the regular paycheques count (a third biweekly one is a bonus, bonus_paycheque). "
                    "General information, never a recommendation of what to buy.")}


def get_fund_screener(user, **kwargs):
    """The funds the user is watching, with figures from their own past weekly prices."""
    from financial_planner.funds import watchlist
    w = watchlist(user)
    return {"ok": True, **w}


def get_review(user, **kwargs):
    """Review: duplicates, statement rows not counted, and merchants needing a category or a decision."""
    from expenses.review import analyse
    r = analyse(user)
    groups = r["to_review"]
    slim = lambda g: {**{k: g[k] for k in ("kind", "merchant", "total", "count", "first", "last", "generic",
                                           "suggested", "suggested_by")}, "ids": g["ids"][:200]}
    return {"ok": True, **{k: v for k, v in r.items() if k not in ("to_review", "recheck")},
            "to_review_count": len(groups),
            "with_a_suggestion": sum(1 for g in groups if g["suggested"]),
            "to_review": [slim(g) for g in groups[:15]],
            "misfiled_found_by_check": [{k: i[k] for k in ("merchant", "current", "suggested", "count", "total")}
                                        for i in r["recheck"][:15]],
            "misfiled_count": len(r["recheck"]),
            "note": ("Don't list every item back to the user: give the counts and a few examples, and send them to "
                     "Accounts → Review, where each merchant has a suggested category and 'Accept all'. To go through "
                     "everything, use check_categories; to apply suggestions after the user says yes, "
                     "accept_category_suggestions.")}


def check_categories(user, **kwargs):
    """Aurora goes through every merchant: suggests categories for those left as Other and
    flags merchants that look filed under the wrong category. Nothing is changed."""
    from expenses.review import analyse, to_review
    from expenses.review_suggest import add_suggestions, ai_available, ai_suggest, recheck
    if not ai_available(user):
        return {"ok": False, "message": "Category checks need Aurora switched on for this account."}
    try:
        filled = ai_suggest(user, add_suggestions(user, to_review(user)))
        flagged = recheck(user)
    except RuntimeError as e:
        return {"ok": False, "message": str(e)}
    r = analyse(user)
    return {"ok": True, "suggested_for_other": filled,
            "left_as_other_with_suggestion": sum(1 for g in r["to_review"] if g["kind"] == "uncategorized" and g["suggested"]),
            "left_without_suggestion": sum(1 for g in r["to_review"] if not g["suggested"]),
            "misfiled": [{k: i[k] for k in ("merchant", "current", "suggested", "count", "total")} for i in r["recheck"][:25]],
            "misfiled_count": len(r["recheck"]),
            "note": "Nothing is changed yet. Summarise, then ask before accept_category_suggestions. "
                    "They can also accept one by one in Accounts → Review."}


def accept_category_suggestions(user, merchants=None, **kwargs):
    """Apply the waiting category suggestions (all, or only these merchants). Only after the user says yes."""
    from expenses.review_suggest import accept_suggestions
    names = [str(m) for m in merchants] if isinstance(merchants, list) and merchants else None
    n = accept_suggestions(user, names)
    return {"ok": True, "message": f"Sorted {n} merchant{'s' if n != 1 else ''}; future statements follow the same categories."}


def resolve_review(user, action, ids=None, category="", merchant="", remember=True, **kwargs):
    """Act on one Review item (expenses/review.py resolve)."""
    from expenses.review import resolve
    return resolve(user, action, ids=ids or [], category=category or "", merchant=str(merchant or "")[:200],
                   remember=remember is not False)


def get_pay_hours(user, **kwargs):
    """Planned, expected (from hours) and actual income."""
    from financial_planner.day_views import local_now
    from financial_planner.pay_hours import overview
    return {"ok": True, **overview(user, local_now(user).date())}


def set_pay_hours(user, weeks=None, source=None, income=None, **kwargs):
    """weeks: [{"week_of": "YYYY-MM-DD" (any day in it), "hours": 32}]"""
    from datetime import timedelta
    from financial_planner.day_views import local_now
    from financial_planner.pay_hours import Bad, HourlyPay, overview, save
    rows = HourlyPay.objects.filter(user=user, recurring_item__is_active=True).select_related("recurring_item")
    if income:
        rows = rows.filter(recurring_item__label__icontains=income)
    rows = list(rows)
    if not rows:
        return {"ok": False, "message": "No income is set up for hours yet. The user sets take-home per hour once in "
                                        "Planner > Payments > Income."}
    if len(rows) > 1:
        return {"ok": False, "message": "Which income? " + ", ".join(r.recurring_item.label for r in rows)}
    rec, today = rows[0].recurring_item, local_now(user).date()
    known = [date.fromisoformat(w["start"]) for i in overview(user, today)["items"] if i["id"] == rec.id
             for p in i["pays"] for w in p["weeks"]]
    out = {}
    for w in weeks or []:
        try:
            day = date.fromisoformat(str(w["week_of"])[:10])
        except (KeyError, TypeError, ValueError):
            return {"ok": False, "message": "week_of must be a date like 2027-01-04."}
        start = next((s for s in known if s <= day <= s + timedelta(days=6)), None)
        if start is None:
            return {"ok": False, "message": f"{day} isn't in the weeks shown ({known[0]} to {known[-1] + timedelta(days=6)})."}
        out[start.isoformat()] = w.get("hours")
    try:
        save(user, rec.id, weeks=out, source=source)
    except Bad as e:
        return {"ok": False, "message": str(e)}
    return {"ok": True, "message": f"Saved hours for {rec.label}.", **overview(user, today)}


def get_forecast(user, when=None, **kwargs):
    """The Forecast page: next 12 months and 5 years, Canada and the India account."""
    from financial_planner.forecast import build, find
    r = build(user)
    if when:
        w = str(when).strip()[:7]
        row = find(r, w)
        if row is None:
            return {"ok": False, "message": "That's outside the forecast: it covers the next 12 months (YYYY-MM) and "
                                            f"the years {r['years'][0]['label']}-{r['years'][-1]['label']} (YYYY)."}
        return {"ok": True, "row": row, "home": r["home"], "milestones": [m for m in r["milestones"] if m["date"].startswith(w)],
                "assumptions": r["assumptions"]}
    slim = lambda row: {k: v for k, v in row.items() if k != "top_payments"}
    return {"ok": True, "home": r["home"], "rate": r["rate"], "months": [slim(x) for x in r["months"] if x],
            "years": r["years"], "milestones": r["milestones"], "assumptions": r["assumptions"]}


def get_shortfall(user, left=None, returned=None, destination="", **kwargs):
    """Will the bank balance go below zero in the next 45 days, and ways to cover it (tried, not saved).
    left/returned: try a trip before it's booked (no income for those days)."""
    from financial_planner.shortfall import check
    trip = None
    if left and returned:
        a, b = _date_arg(left), _date_arg(returned)
        if not (a and b) or b < a:
            return {"ok": False, "message": "left and returned must be dates (YYYY-MM-DD), returned after left."}
        trip = (a, b, str(destination or "")[:80])
    return {"ok": True, **check(user, trip=trip)}


def fix_shortfall(user, month, changes, **kwargs):
    """Save one-month Planner changes the user picked from get_shortfall's options."""
    from financial_planner.shortfall import apply, check
    try:
        made = apply(user, month, [c for c in (changes or []) if isinstance(c, dict)])
    except (TypeError, ValueError):
        return {"ok": False, "message": "month must be YYYY-MM."}
    r = check(user)
    return {"ok": bool(made) or bool(r["changes"]), "saved": made, **r,
            "message": "Saved for that month only; the Planner puts the month back if it's undone (undo_shortfall_fix)."}


def undo_shortfall_fix(user, month=None, kind=None, **kwargs):
    """Put a month back: remove the one-month changes (all of that month's, or one kind)."""
    from financial_planner.models import MonthChange
    from financial_planner.shortfall import check
    qs = MonthChange.objects.filter(user=user)
    if month:
        try:
            y, m = (int(x) for x in str(month).split("-"))
        except ValueError:
            return {"ok": False, "message": "month must be YYYY-MM."}
        qs = qs.filter(year=y, month=m)
    if kind:
        qs = qs.filter(kind=kind)
    n = qs.count()
    qs.delete()
    return {"ok": True, "removed": n, **check(user)}


def check_premiums(user, months=6, **kwargs):
    """Were the premiums, instalments and deposits paid? Checked against the statements."""
    from financial_planner.premium_check import check, describe
    r = check(user, months=max(1, min(int(months or 6), 12)))
    return {"ok": True, **r, "to_look_at": describe(r)}


def get_investments(user, name=None, **kwargs):
    from financial_planner.models import Investment
    qs = Investment.objects.filter(user=user).prefetch_related("payments")
    if name:
        inv, error = _find_investment(qs, name)
        if error:
            return {"ok": False, "message": error}
        return {"ok": True, "investments": [_investment_brief(inv)]}
    items = [_investment_brief(i) for i in qs]
    return {"ok": True, "count": len(items), "investments": items,
            "note": "Amounts are in each investment's own currency."}


def update_investment_value(user, name, value, date=None, **kwargs):
    """A new cash value (insurance) or balance (RD/FD) from a statement or app."""
    from types import SimpleNamespace
    from financial_planner.models import Investment
    from financial_planner.serializers import InvestmentSerializer
    inv, error = _find_investment(Investment.objects.filter(user=user), name)
    if error:
        return {"ok": False, "message": error}
    if inv.kind == "chit":
        return {"ok": False, "message": "A chit has no single value; log its monthly payment instead."}
    try:
        amount = _to_decimal(value, "value")
    except ValueError as e:
        return {"ok": False, "message": str(e)}
    on = _parse_date(date)
    if inv.kind == "insurance" and inv.plan:
        plan = dict(inv.plan)
        plan["values"] = [v for v in plan.get("values", []) if v.get("date") != on.isoformat()] + \
                         [{"date": on.isoformat(), "fund": float(amount)}]
        data = {"plan": plan}
    else:
        data = {"current_value": str(amount), "current_value_date": on.isoformat()}
    ser = InvestmentSerializer(inv, data=data, partial=True, context={"request": SimpleNamespace(user=user)})
    if not ser.is_valid():
        return {"ok": False, "message": f"Couldn't save that: {ser.errors}"}
    ser.save()
    return {"ok": True, "message": f"{inv.name}: value set to {inv.currency} {amount:,.2f} on {on:%b %d, %Y}."}


def add_chit_payment(user, name, amount, date=None, note="", **kwargs):
    from financial_planner.models import Investment, InvestmentPayment
    inv, error = _find_investment(Investment.objects.filter(user=user, kind="chit"), name, "chit")
    if error:
        return {"ok": False, "message": error}
    try:
        amt = _to_decimal(amount)
    except ValueError as e:
        return {"ok": False, "message": str(e)}
    if amt <= 0:
        return {"ok": False, "message": "The amount must be more than 0."}
    on = _parse_date(date)
    InvestmentPayment.objects.create(investment=inv, date=on, amount=amt, note=str(note or "")[:200])
    return {"ok": True, "message": f"Logged {inv.currency} {amt:,.2f} paid to {inv.name} on {on:%b %d, %Y}."}


def list_goals(user, **kwargs):
    from financial_planner.models import SavingsGoal
    from financial_planner.serializers import SavingsGoalSerializer
    goals = SavingsGoalSerializer(SavingsGoal.objects.filter(user=user), many=True).data
    return {"ok": True, "currency": "CAD", "goals": [dict(g) for g in goals]}


def add_goal(user, name, target, target_date=None, saved=0, **kwargs):
    from financial_planner.models import SavingsGoal
    name = str(name or "").strip()[:60]
    if len(name) < 2:
        return {"ok": False, "message": "Give the goal a name."}
    try:
        tgt, have = _to_decimal(target, "target"), _to_decimal(saved or 0, "saved")
    except ValueError as e:
        return {"ok": False, "message": str(e)}
    if tgt <= 0 or have < 0:
        return {"ok": False, "message": "The target must be more than 0."}
    when = None
    if target_date:
        try:
            when = datetime.strptime(str(target_date)[:10], "%Y-%m-%d").date()
        except ValueError:
            return {"ok": False, "message": "target_date must be a date like 2027-06-30."}
    goal = SavingsGoal.objects.create(user=user, name=name, target=tgt, saved=have, target_date=when)
    return {"ok": True, "message": f"Added the goal '{goal.name}': ${tgt:,.2f}" + (f" by {when:%b %Y}" if when else "") + "."}


def add_to_goal(user, name, amount, **kwargs):
    """Money put aside for a goal (a negative amount takes some out)."""
    from financial_planner.models import SavingsGoal
    goal, error = _find_one(SavingsGoal.objects.filter(user=user), "name", name, "goal")
    if error:
        return {"ok": False, "message": error}
    try:
        amt = _to_decimal(amount)
    except ValueError as e:
        return {"ok": False, "message": str(e)}
    goal.saved = max(goal.saved + amt, Decimal("0.00"))
    goal.save(update_fields=["saved"])
    done = " That's the goal reached. Well done!" if goal.saved >= goal.target else ""
    verb = "Added" if amt >= 0 else "Took out"
    return {"ok": True, "message": f"{verb} ${abs(amt):,.2f} {'to' if amt >= 0 else 'from'} '{goal.name}': "
                                   f"${goal.saved:,.2f} of ${goal.target:,.2f} saved.{done}"}


def delete_goal(user, name, **kwargs):
    from financial_planner.models import SavingsGoal
    goal, error = _find_one(SavingsGoal.objects.filter(user=user), "name", name, "goal")
    if error:
        return {"ok": False, "message": error}
    label = goal.name
    goal.delete()
    return {"ok": True, "message": f"Removed the goal '{label}'."}


def get_debt_history(user, name=None, months=12, **kwargs):
    """How a card or loan balance has moved: each statement (closing balance,
    paid, spent, interest) for cards, and every Planner balance change (with the
    reason: a payment ticked, monthly interest, a statement) for any debt."""
    from datetime import timedelta
    from activity.models import ActivityLog
    from expenses.card_debts import card_history, payments_since
    from expenses.models import Account
    try:
        months = min(max(int(months or 12), 1), 36)
    except (TypeError, ValueError):
        months = 12
    qs = Debt.objects.filter(user=user)
    if name:
        debt, error = _find_one(qs, "name", name, "debt")
        if error:
            return {"ok": False, "message": error}
        debts = [debt]
    else:
        debts = list(qs.filter(is_active=True))
    since = date.today() - timedelta(days=31 * months)
    out = []
    for d in debts:
        row = {"name": d.name, "planner_balance_now": str(d.current_balance), "active": d.is_active}
        if d.original_currency:
            row["in_" + d.original_currency] = str(d.original_current_balance)
        # Statements, for cards linked to an account.
        statements = []
        for acc in Account.objects.filter(user=user, debt=d):
            hist = [h for h in card_history(acc) if h["period_end"] >= since.isoformat()]
            statements += [{"account": acc.name, "period_end": h["period_end"], "closing_balance": h["new_balance"],
                            "paid": h["paid"], "spent": h["spent"], "interest": h["interest"]} for h in hist]
            if hist and hist[-1]["new_balance"] is not None:
                paid_after = payments_since(acc, date.fromisoformat(hist[-1]["period_end"]))
                row.setdefault("paid_since_last_statement", [])
                row["paid_since_last_statement"] += [
                    {"date": t.date.isoformat(), "amount": str(-t.amount), "from": t.account.name} for t in paid_after[:10]]
        statements.sort(key=lambda h: h["period_end"])
        if statements:
            row["statements"] = statements
            first, last = statements[0]["closing_balance"], statements[-1]["closing_balance"]
            if first is not None and last is not None:
                row["statement_change"] = {"from": statements[0]["period_end"], "to": statements[-1]["period_end"],
                                           "change": str(Decimal(last) - Decimal(first))}
        # Every change to the Planner balance, with why.
        changes = []
        for log in ActivityLog.objects.filter(user=user, area="debt", object_id=d.id,
                                              created_at__date__gte=since).order_by("created_at")[:200]:
            for c in log.changes or []:
                if c.get("field") == "current_balance" and c.get("before") is not None:
                    changes.append({"date": log.created_at.date().isoformat(), "before": c["before"],
                                    "after": c["after"], "why": log.reason or log.action, "by": log.get_source_display()})
        if changes:
            row["planner_changes"] = changes[-25:]
            row["planner_change"] = str(Decimal(changes[-1]["after"]) - Decimal(changes[0]["before"]))
            row["planner_change_from"] = changes[0]["date"]
        if not statements and not changes:
            row["note"] = "No statements or recorded balance changes in this period."
        out.append(row)
    return {"ok": True, "months": months, "debts": out,
            "note": "Negative change = the balance went down. Card statements are the bank's figures; "
                    "Planner changes are the user's own balance (payments ticked, monthly interest, statements)."}


# ── My day: the week's hours, goals that need time, tasks and day plans ──

_WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def _day_brief(user):
    from financial_planner.day_views import overview
    d = overview(user)
    return {"now": d["now"], "today": d["today"], "tomorrow": d["tomorrow"], "profile": d["profile"],
            "this_week_hours": d["week"]["days"], "next_week_hours": d["next_week"]["days"],
            "next_week_start": d["next_week"]["start"], "this_week_start": d["week"]["start"],
            "tomorrow_work": d["tomorrow_work"], "goals": d["goals"], "tasks": d["tasks"],
            "plan_today": d["plans"]["today"], "plan_tomorrow": d["plans"]["tomorrow"], "prompts": d["prompts"],
            "note": "Weekday keys in hours: 0 = Monday ... 6 = Sunday. Times are the user's local time."}


def get_my_day(user, **kwargs):
    return {"ok": True, **_day_brief(user)}


def set_work_hours(user, days, week="next", **kwargs):
    """days: {"mon": "09:00-17:00", "sat": "off", ...}; missing days are off."""
    from financial_planner.day_views import Bad, _blocks, local_now, monday
    from financial_planner.day_models import WorkWeek
    from datetime import timedelta
    if not isinstance(days, dict):
        return {"ok": False, "message": "days must map weekdays to hours, e.g. {'mon': '09:00-17:00', 'sat': 'off'}."}
    start = monday(local_now(user).date()) + timedelta(days=7 if week == "next" else 0)
    out = {}
    try:
        for i, name in enumerate(_WEEKDAYS):
            raw = next((v for k, v in days.items() if str(k).lower()[:3] == name), "off")
            raw = str(raw or "off").strip().lower()
            if raw in ("off", "none", "no", "", "day off"):
                out[str(i)] = []
                continue
            blocks = [p.strip().split("-") for p in raw.replace("–", "-").replace(" to ", "-").split(",")]
            out[str(i)] = _blocks([[a.strip(), b.strip()] for a, b in blocks], name.title())
    except (Bad, ValueError) as e:
        return {"ok": False, "message": f"{e} Use 24-hour times like '09:00-17:00', or 'off'."}
    WorkWeek.objects.update_or_create(user=user, week_start=start, defaults={"days": out})
    worked = [f"{_WEEKDAYS[int(k)].title()} {', '.join(f'{a}-{b}' for a, b in v)}" for k, v in out.items() if v]
    return {"ok": True, "message": f"Saved working hours for the week of {start:%b %d}: " + ("; ".join(worked) or "no work days") + "."}


def add_time_goal(user, name, minutes_per_day=60, deadline=None, when="any", **kwargs):
    from financial_planner.day_models import TimeGoal
    from financial_planner.day_views import Bad, _goal_fields
    try:
        fields = _goal_fields({"name": name, "minutes_per_day": minutes_per_day, "deadline": deadline, "when": when or "any"})
    except Bad as e:
        return {"ok": False, "message": str(e)}
    goal = TimeGoal.objects.create(user=user, **fields)
    return {"ok": True, "message": f"Added the goal '{goal.name}': {goal.minutes_per_day} minutes a day"
            + (f" until {goal.deadline:%b %d, %Y}" if goal.deadline else "") + ". It's put into each day's plan."}


def add_day_task(user, title, date=None, minutes=30, at=None, **kwargs):
    from financial_planner.day_models import DayTask
    from financial_planner.day_views import Bad, _task_fields
    try:
        fields = _task_fields({"title": title, "minutes": minutes or 30, "date": date, "at": at})
    except Bad as e:
        return {"ok": False, "message": str(e)}
    t = DayTask.objects.create(user=user, **fields)
    when = f" on {t.date:%a %b %d}" if t.date else ""
    return {"ok": True, "message": f"Added '{t.title}' ({t.minutes} min){when}" + (f" at {t.at:%H:%M}" if t.at else "") + "."}


def plan_day(user, date, wake_time=None, bed_time=None, working=None, work_start=None, work_end=None, **kwargs):
    """Build that day's time slots: around work, with the goals and the day's tasks."""
    from financial_planner.day_views import Bad, _date, _time, hhmm, make_plan, profile, work_on
    prof = profile(user)
    try:
        day = _date(date, "date")
        wake = _time(wake_time, "wake_time") if wake_time else prof.wake_time
        bed = _time(bed_time, "bed_time") if bed_time else prof.bed_time
        if work_start and work_end:
            work = [[hhmm(_time(work_start, "work_start")), hhmm(_time(work_end, "work_end"))]]
        else:
            work = work_on(user, day)
    except Bad as e:
        return {"ok": False, "message": str(e)}
    if working is False:
        work = []
    plan = make_plan(user, day, wake, bed, bool(work), work)
    return {"ok": True, "message": f"Planned {day:%A %b %d}.",
            "slots": [f"{x.start:%H:%M}-{x.end:%H:%M} {x.title}" for x in plan.slots.all()],
            "did_not_fit": plan.unplaced}


def log_smoke(user, smoked, date=None, **kwargs):
    """Smoke-free today (or not): the streak on My day."""
    from datetime import timedelta
    from financial_planner.day_models import SmokeLog
    from financial_planner.day_views import _date, local_now, smoke_json
    today = local_now(user).date()
    day = _date(date, "date") if date else today
    if not today - timedelta(days=7) <= day <= today:
        return {"ok": False, "message": "Only today or the last week."}
    SmokeLog.objects.update_or_create(user=user, date=day, defaults={"smoked": bool(smoked)})
    s = smoke_json(user, today)
    return {"ok": True, "message": f"Noted: {'smoked' if smoked else 'smoke-free'} on {day:%a %b %d}.",
            "streak_days": s["streak"], "best_days": s["best"], "saved": s["saved"]}


def set_debt_order(user, names=None, **kwargs):
    """Urgent debts, paid first in this order (a friend's loan); everything else
    stays highest interest first. No names: no urgent debts."""
    from financial_planner.services import sync_current_month
    mine = Debt.objects.filter(user=user, is_active=True)
    if not names:
        Debt.objects.filter(user=user).update(priority=None)
        recalculate_avalanche_order(user)
        sync_current_month(user)
        return {"ok": True, "message": "No urgent debts: back to paying the highest interest rate first."}
    if isinstance(names, str):
        names = [names]
    if len(names) > 3:
        return {"ok": False, "message": "Up to 3 urgent debts; the rest stay highest interest first. Which 3?"}
    chosen = []
    for n in names:
        debt, error = _find_one(mine, "name", n, "debt")
        if error:
            return {"ok": False, "message": error}
        if debt not in chosen:
            chosen.append(debt)
    Debt.objects.filter(user=user).update(priority=None)
    for rank, d in enumerate(chosen, start=1):
        Debt.objects.filter(pk=d.pk).update(priority=rank)
    recalculate_avalanche_order(user)
    sync_current_month(user)
    return {"ok": True, "message": "Urgent, paid first: " + ", ".join(f"{i}. {d.name}" for i, d in enumerate(chosen, 1))
            + ". The rest stay highest interest first."}


def tick_slot(user, title, date=None, done=True, **kwargs):
    from financial_planner.day_models import Slot
    from financial_planner.day_views import _date, local_now
    day = _date(date, "date") if date else local_now(user).date()
    slot, error = _find_one(Slot.objects.filter(plan__user=user, plan__date=day), "title", title, "slot")
    if error:
        return {"ok": False, "message": error}
    slot.done = bool(done)
    slot.save(update_fields=["done"])
    if slot.task_id:
        slot.task.done = slot.done
        slot.task.save(update_fields=["done"])
    return {"ok": True, "message": f"{'Ticked' if slot.done else 'Unticked'} {slot.title} ({slot.start:%H:%M})."}


def get_bank_balance(user, **kwargs):
    """Bank accounts with a typed-in balance: balance, overdraft, available."""
    from expenses.account_views import available_for
    data = available_for(user)
    rows = [{k: a.get(k) for k in ("name", "kind", "current_balance", "balance_updated_at", "estimated_balance",
                                   "overdraft_limit", "available")} for a in data["accounts"]]
    if not any(r["current_balance"] is not None for r in rows):
        return {"ok": True, "accounts": rows, "message": "No bank balance typed in yet (Accounts page, or tell me)."}
    return {"ok": True, "accounts": rows, "total_available": data["total_available"], "total_balance": data["total_balance"],
            "estimated": data["estimated"],
            "note": "estimated_balance = the typed balance minus Planner payments ticked since, plus pay due since; available = balance + overdraft."}


def update_bank_balance(user, balance, account=None, overdraft=None, **kwargs):
    """The user's bank balance as they see it in their bank app now."""
    from django.utils import timezone
    from expenses.models import Account
    qs = Account.objects.filter(user=user, closed=False, kind__in=("chequing", "savings"))
    if account:
        acct, err = _find_one(qs, "name", account, "bank account")
        if err:
            return {"ok": False, "message": err}
    else:
        rows = list(qs[:3])
        if len(rows) != 1:
            names = ", ".join(a.name for a in rows) or "none"
            return {"ok": False, "message": f"Which bank account? ({names})" if rows else "No bank account yet: add one on the Accounts page."}
        acct = rows[0]
    from expenses.account_views import _amount
    try:
        acct.current_balance = _amount(balance, "balance", allow_negative=True)
        if overdraft is not None:
            acct.overdraft_limit = _amount(overdraft, "overdraft", allow_negative=False)
    except ValueError as e:
        return {"ok": False, "message": str(e)}
    acct.balance_updated_at = timezone.now()
    acct.save(update_fields=["current_balance", "overdraft_limit", "balance_updated_at"])
    return {"ok": True, "message": f"{acct.name} balance set to {acct.current_balance}.",
            "available": str(acct.current_balance + (acct.overdraft_limit or 0))}


def get_card_status(user, **kwargs):
    """Credit cards now: balance, limit, usage, and the monthly usage plan."""
    from financial_planner.day_views import local_now
    from financial_planner.usage_plan import card_status
    s = card_status(user, local_now(user).date())
    if s.get("strategy") != "usage" and s.get("this_month_target"):
        s["target_note"] = ("The Planner isn't paying the cards by the target: to_pay_off_this_month and payments are "
                            "what reaching it WOULD take, not planned payments. What's planned: planner_payments; "
                            "where the cards end this month: this_month_end.")
    from financial_planner.statement_close import closing_soon
    try:
        s["statements_closing"] = [{**c, **{k: str(c[k]) for k in ("planned", "new_spending", "to_target")}}
                                   for c in closing_soon(user, local_now(user).date(), days=31, everything=True)]
    except Exception:                       # the cards still show without it
        s["statements_closing"] = []
    return {"ok": True, **s}


def get_extra_paid(user, **kwargs):
    """This month card by card: planned, paid, extra over the plan, still to pay, and
    whether the payments show on the bank statements; plus the extra paid this year."""
    from financial_planner.day_views import local_now
    from financial_planner.extra_paid import extra_summary
    return {"ok": True, **extra_summary(user, local_now(user).date()),
            "note": "extra = paid minus planned (negative: paid less than planned). check: matches / differs "
                    "(statements cover the month and don't add up) / waiting (statements don't reach this far yet)."}


def add_extra_payment(user, debt, amount, paid_on=None, note="", **kwargs):
    """Paid extra on a debt outside the Planner's payments: its balance comes down now."""
    from datetime import date as _date
    from financial_planner.day_views import local_now
    from financial_planner.extra_paid import record_extra
    found, error = _find_one(Debt.objects.filter(user=user, is_active=True), "name", debt, "debt")
    if error:
        return {"ok": False, "message": error}
    today = local_now(user).date()
    try:
        when = _date.fromisoformat(str(paid_on)[:10]) if paid_on else today
        if when > today:
            return {"ok": False, "message": "The date can't be in the future."}
        x = record_extra(user, found, _to_decimal(amount, "amount"), when, str(note or ""))
    except ValueError as e:
        return {"ok": False, "message": str(e)}
    found.refresh_from_db()
    return {"ok": True, "message": f"Recorded ${x.amount} extra on {found.name} ({when:%b} {when.day}). "
                                   f"Balance now ${found.current_balance}.",
            "balance": str(found.current_balance)}


def set_card_usage_plan(user, targets=None, step_down=None, strategy=None, rule=None, **kwargs):
    """Monthly card usage targets ({"2026-12": 90, ...} or a step down like
    90% then 5% less a month), and/or how the Planner pays the cards."""
    from django.db import transaction
    from financial_planner.day_views import local_now
    from financial_planner.services import sync_current_month
    from financial_planner.usage_plan import set_rule, set_strategy, set_targets, step_down as make_steps
    if not targets and not step_down and not strategy and not rule:
        return {"ok": False, "message": "Give the months and targets (e.g. {\"2026-12\": 90}), a step down, or a strategy."}
    saved, parts = {}, []
    try:
        with transaction.atomic():
            if rule:
                r = rule if isinstance(rule, dict) else {}
                saved_rule = set_rule(user, r.get("start"), r.get("step"), r.get("floor", 30), today=local_now(user).date())
                parts.append(f"plan set to {saved_rule['start']}% this month, {saved_rule['step']}% lower each month, "
                             f"stopping at {saved_rule['floor']}% - every month works itself out")
            if targets:
                if not isinstance(targets, dict):
                    return {"ok": False, "message": "targets must be {month: percent}."}
                saved.update(set_targets(user, targets))
            if step_down:
                s = step_down if isinstance(step_down, dict) else {}
                saved.update(make_steps(user, s.get("start"), s.get("step"), s.get("months", 6),
                                        today=local_now(user).date()))
            if strategy:
                pick = None
                if strategy == "double" and kwargs.get("leftover_debt"):
                    from assistant.debt_plan import match
                    from financial_planner.outlook import _debts
                    hit = match([d for d in _debts(user) if not d["is_card"]], kwargs["leftover_debt"])
                    if hit is None:
                        return {"ok": False, "message": f"No single debt (not a card) matches '{kwargs['leftover_debt']}'."}
                    pick = hit["id"]
                set_strategy(user, strategy, leftover=pick, base=kwargs.get("double_base") if strategy == "double" else None)
                if strategy == "double":
                    from financial_planner.usage_plan import double_base, leftover_debt
                    to = leftover_debt(user)
                    parts.append(f"cards paid double their bank minimums, at least ${double_base(user):,.0f} each, the leftover to " + (to.name if to else "no debt yet"))
                else:
                    parts.append("cards paid by " + ("the usage targets" if strategy == "usage" else "avalanche (highest rate first)"))
    except ValueError as e:
        return {"ok": False, "message": str(e)}
    sync_current_month(user)
    if saved:
        parts.insert(0, "targets " + ", ".join(f"{m} {t}%" for m, t in saved.items()))
    status = get_card_status(user)
    return {"ok": True, "message": "Card plan saved: " + "; ".join(parts) + ".",
            "strategy": status.get("strategy"), "usage_percent": status["usage_percent"], "plan": status["plan"],
            "to_pay_off_this_month": status.get("to_pay_off_this_month")}


def get_before_payday(user, **kwargs):
    """What has to be paid before the next paycheque (card payments by their
    due date), and what's in the bank."""
    from financial_planner.day_views import local_now
    from financial_planner.paydates import before_payday
    out = {"ok": True, **before_payday(user, local_now(user).date())}
    try:
        from expenses.account_views import available_for
        out["bank_available"] = available_for(user).get("total_available")
    except Exception:
        pass
    return out


def get_credit_score(user, **kwargs):
    """Latest Equifax/TransUnion scores the user entered, and the outlook."""
    from financial_planner.credit import summary
    from financial_planner.day_views import local_now
    out = summary(user, local_now(user).date())
    out["ok"] = True
    out["note"] = ("Outlook ranges are rough estimates from card usage only (the bureaus' formulas aren't public); "
                   "show them as ranges and say so. A month's payments show in the score about a month later.")
    return out


def add_credit_score(user, bureau, score, as_of=None, **kwargs):
    from financial_planner.credit import BUREAUS, CreditScore
    from financial_planner.day_views import local_now
    if bureau not in dict(BUREAUS):
        return {"ok": False, "message": "bureau is equifax (Borrowell) or transunion (Credit Karma)."}
    try:
        score = int(score)
    except (TypeError, ValueError):
        return {"ok": False, "message": "The score must be a number."}
    if not 300 <= score <= 900:
        return {"ok": False, "message": "Canadian scores are between 300 and 900."}
    day = _parse_date(as_of) if as_of else local_now(user).date()
    CreditScore.objects.update_or_create(user=user, bureau=bureau, as_of=day, defaults={"score": score})
    return {"ok": True, "message": f"Saved {dict(BUREAUS)[bureau]} {score} on {day}."}


def get_encouragement(user, topic=None, **kwargs):
    """Lines and tips for a craving or a hard day, plus the smoke-free streak."""
    from financial_planner.day_views import local_now, smoke_json
    from .encourage import encouragement
    out = {"ok": True, **encouragement(topic, local_now(user).date())}
    try:
        s = smoke_json(user, local_now(user).date())
        out["smoke_free_streak_days"], out["best_streak_days"], out["saved_by_not_smoking"] = s["streak"], s["best"], s["saved"]
    except Exception:
        pass
    return out


def get_daily_brief(user, **kwargs):
    """Everything for a morning brief in one call."""
    from financial_planner.day_views import local_now, smoke_json
    from .encourage import thought_for_today
    today = local_now(user).date()
    out = {"ok": True}
    parts = {
        "day": lambda: {k: v for k, v in _day_brief(user).items()
                        if k in ("now", "today", "plan_today", "tasks", "goals", "this_week_hours")},
        "bills_due": lambda: get_upcoming_payments(user),
        "bank": lambda: get_bank_balance(user),
        "cards": lambda: get_card_status(user),
        "alerts": lambda: get_alerts(user),
        "noticed": lambda: __import__("assistant.noticing", fromlist=["noticed"]).noticed(user, today=today),
        "before_next_paycheque": lambda: get_before_payday(user),
        "thought_for_today": lambda: thought_for_today(today),
        "smoke_free": lambda: {k: v for k, v in smoke_json(user, today).items() if k in ("used", "streak", "best", "saved", "smoked_today")},
        "citizenship": lambda: {k: v for k, v in _citizen_brief(user).items()
                                if k in ("days_counted", "needed", "earliest_apply_date", "away_now", "next_trip")},
    }
    for name, fn in parts.items():
        try:
            out[name] = fn()
        except Exception:
            out[name] = {"ok": False, "message": "Couldn't load this part."}
    return out


def _citizen_brief(user):
    from financial_planner.citizen_views import overview
    o = overview(user)
    return {"pr_date": o["pr_date"], "days_counted": o["counted"]["total"], "needed": o["counted"]["needed"],
            "days_left": o["counted"]["left"], "half_day_credit": o["counted"]["half_credit"],
            "eligible_now": o["eligible_now"], "earliest_apply_date": o["eligible_on"],
            "away_now": o["away_now"], "next_trip": o["next_trip"],
            "trips": [{k: t[k] for k in ("left", "returned", "destination", "reason", "days_away")} for t in o["trips"][:30]],
            "address_gaps": o["gaps"]["addresses"], "work_study_gaps": o["gaps"]["activities"],
            "days_by_country": o["countries"], "half_day_permits_entered": o["has_stays"],
            "tax_years": o["taxes"], "language_proof": o["language_proof"], "police_certificate_stays": o["police"],
            "ready_checklist": o["checklist"]}


def get_citizenship(user, **kwargs):
    """Citizenship record: days in Canada counted, earliest date to apply, trips, gaps."""
    return {"ok": True, **_citizen_brief(user)}


def add_trip(user, left, destination, returned=None, reason="vacation", notes="", **kwargs):
    """A trip outside Canada (past or planned)."""
    from financial_planner.citizen_models import Trip
    from financial_planner.citizen_views import Bad, KINDS
    try:
        values = KINDS["trips"]["fields"]({"left": left, "returned": returned, "destination": destination,
                                            "reason": reason, "notes": notes})
    except Bad as e:
        return {"ok": False, "message": str(e)}
    if values["returned"] and values["returned"] < values["left"]:
        return {"ok": False, "message": "The return date is before the date you left."}
    Trip.objects.create(user=user, **values)
    brief = _citizen_brief(user)
    return {"ok": True, "message": f"Trip to {values['destination']} saved.",
            "earliest_apply_date": brief["earliest_apply_date"], "days_counted": brief["days_counted"]}


def update_trip(user, destination=None, left=None, returned=None, new_left=None, **kwargs):
    """Change a trip (most often: add the date you came back). Finds it by its
    departure date, or else the latest trip to that destination."""
    from financial_planner.citizen_models import Trip
    from financial_planner.citizen_views import Bad, _date
    try:
        qs = Trip.objects.filter(user=user)
        if left:
            qs = qs.filter(left=_date(left, "left"))
        if destination:
            qs = qs.filter(destination__icontains=destination.strip())
        trip = qs.order_by("-left").first()
        if not trip:
            return {"ok": False, "message": "I couldn't find that trip."}
        if new_left:
            trip.left = _date(new_left, "new_left")
        if returned is not None:
            trip.returned = _date(returned, "returned")
    except Bad as e:
        return {"ok": False, "message": str(e)}
    if trip.returned and trip.returned < trip.left:
        return {"ok": False, "message": "The return date is before the date you left."}
    trip.save()
    brief = _citizen_brief(user)
    return {"ok": True, "message": f"Trip to {trip.destination} updated.",
            "earliest_apply_date": brief["earliest_apply_date"], "days_counted": brief["days_counted"]}


def get_next_month_plan(user, **kwargs):
    """Next month's Planner preview: what its checklist will hold."""
    from financial_planner.services import preview_next_month
    p = preview_next_month(user)
    money = lambda v: str(v) if v is not None else None
    rows = lambda items: [{"label": r["label"], "amount": money(r["amount"]), "due_day": r["due_day"],
                           "category": r["category"], "auto_debit": r["is_auto_debit"]} for r in items]
    debt = [r for r in p["payments"] if r["category"] in ("debt_min", "debt_extra")]
    return {"ok": True, "month": f"{p['year']}-{p['month']:02d}", "payments": rows(p["payments"]),
            "income": rows(p["income"]), "income_total": money(p["income_total"]),
            "payments_total": money(p["payments_total"]),
            "debt_payments_total": money(sum((r["amount"] for r in debt), Decimal("0")) + (p.get("extra") or 0)),
            "left_over": money(p["left_over"]),
            "extra_payment_to": p["extra_to"] or None, "extra_payment": money(p.get("extra")),
            "card_usage": p.get("card_usage"),
            "note": "A preview from projected balances; card amounts are estimates until the card's next statement is uploaded."}


def get_month_breakdown(user, month=None, **kwargs):
    """Analytics → "From your statements" for one month."""
    from expenses.statement_breakdown import breakdown
    ym = str(month)[:7] if month else None
    b = breakdown(user, ym)
    sections = [{"title": s["title"], "counted_as_spending": s["counted"], "total": s["total"], "note": s["note"],
                 "groups": [{"name": g["name"], "total": g["total"], "count": g["count"]} for g in s["groups"]]}
                for s in b["sections"]]
    return {"ok": True, "month": b["month"], "months_available": b["months"][:24], "spent": b["spent"],
            "income": b["income"], "left": b["left"], "left_bank_accounts": b["bank_out"],
            "statements_only": b["statements_only"], "sections": sections,
            "note": "From the uploaded statements. Card purchases aren't spending here: payments to the cards are "
                    "(get_card_spending breaks the purchases down)."}


def get_year_summary(user, year=None, **kwargs):
    """Analytics → Year: one year's income and expenses."""
    from expenses.year_summary import year_summary
    return {"ok": True, **year_summary(user, year)}


def get_transit(user, month=None, **kwargs):
    """Analytics → Transit: a month of PRESTO trips."""
    from expenses.transit import summary
    return {"ok": True, **summary(user, month)}


def get_card_spending(user, months=6, **kwargs):
    from expenses.card_spending import analysis
    try:
        months = min(max(int(months or 6), 1), 24)
    except (TypeError, ValueError):
        months = 6
    return {"ok": True, **analysis(user, months)}


# ── Cash flow, transfers to India, debt outlook, net worth (the app's Planner pages) ──

def _date_arg(v):
    from datetime import date as _d
    try:
        return _d.fromisoformat(str(v)[:10]) if v else None
    except ValueError:
        return None


def get_cash_flow(user, from_date=None, to_date=None, days=None, keep_at_least=None, balance=None,
                  include_days=False, what_if=None, **kwargs):
    """The Cash flow page: bank balance day by day from today's balance, paycheque by
    paycheque (after pay, lowest, left before next pay, safe to spend), the tightest point."""
    from datetime import timedelta
    from financial_planner.cashflow import build_cashflow
    from financial_planner.day_views import local_now
    today = local_now(user).date()
    start, end = _date_arg(from_date), _date_arg(to_date)
    try:
        n = min(max(int(days), 7), 366) if days else None
    except (TypeError, ValueError):
        n = None
    if end is None:
        end = today + timedelta(days=n or 60)
    end = min(end, today + timedelta(days=366))
    def dec(v):
        try:
            d = Decimal(str(v)).quantize(Decimal("0.01"))
            return d if d.is_finite() and abs(d) < 10 ** 9 else None
        except Exception:
            return None
    keep = dec(keep_at_least)
    out = build_cashflow(user, balance=dec(balance), today=today, start=start, end=end,
                         keep=keep if keep and keep > 0 else None,
                         what_if=[c for c in (what_if or []) if isinstance(c, dict)])
    money = lambda v: str(Decimal(v).quantize(Decimal("0.01")))
    periods = [{
        "payday": p["date"], "pay": money(p["pay"]), "pay_label": p["label"], "until": p["end"],
        "is_stretch_before_first_payday": p["first"], "balance_before_pay": money(p["before"]),
        "after_pay": money(p["after"]), "other_income_in_period": money(p["in"]),
        "bills_out": money(p["out"]), "lowest": money(p["lowest"]), "lowest_date": p["lowest_date"],
        "left_before_next_pay": money(p["left"]), "safe_to_spend": money(p["safe"]),
        "held_back_for": ({"date": p["held_for"]["date"], "balance": money(p["held_for"]["balance"])}
                          if p.get("held_for") else None),
    } for p in out["periods"]]
    result = {
        "ok": True, "today": out["today"], "from": out["from"], "to": out["end"],
        "balance_today": money(out["start_balance"]), "balance_source": out["balance_source"],
        "balance_on_from_date": money(out["opening_balance"]), "end_balance": money(out["end_balance"]),
        "money_in": money(out["money_in"]), "money_out": money(out["money_out"]),
        "lowest": {"balance": money(out["lowest"]), "date": out["lowest_date"]},
        "highest": {"balance": money(out["highest"]), "date": out["highest_date"]},
        "first_below_zero": ({**out["first_short"], "balance": money(out["first_short"]["balance"])}
                             if out["first_short"] else None),
        "tightest_point_6_months": ({"date": out["tightest"]["date"], "balance": money(out["tightest"]["balance"])}
                                    if out.get("tightest") else None),
        "keep_at_least": money(out["keep"]),
        "paycheques": periods,
        **({"what_if": out["what_if"], "what_if_note": "A what-if: these figures include the changes; the Planner "
                                                         "and the Cash flow page are not changed."} if out["what_if"] else {}),
        "note": ("From today's bank balance, the Planner's pay and bills on their dates (card bills paid by card are "
                 "left out; groceries and other everyday spending only if they're in Recurring). Safe to spend looks "
                 "6 months ahead and adds up across paycheques; held_back_for names the later low point it saves for."),
    }
    if include_days:
        result["days"] = [{"date": e["date"], "label": e["label"], "amount": money(e["amount"]),
                           "balance": money(e["balance"]), "last_payment": e.get("final", False)}
                          for e in out["events"][:200]]
    result["loans_ending"] = [{"label": e["label"], "date": e["date"], "amount": money(-e["amount"])}
                              for e in out["events"] if e.get("final")]
    return result


def get_india_transfers(user, _ctx=None, **kwargs):
    """The Transfers to India card: rupee payments grouped into one or two transfers a month, on paydays."""
    from financial_planner.day_views import local_now
    from financial_planner.india import india_transfers
    ctx = _ctx or {}
    rates = ctx.get("rates") or _server_rates(user) or {}
    rate = Decimal(str(rates["INR"])) if rates.get("INR") else None
    out = india_transfers(user, local_now(user).date(), rate)
    out["ok"] = True
    out["note"] = ("Each transfer goes on a payday at least 3 days before what it covers is due; 'late' means the "
                   "payday is closer than that (use a fast transfer). CAD uses today's rate and leaves out fees.")
    return out


def get_debt_outlook(user, budget=None, target_months=None, extra_per_month=None, lump_sum=None, **kwargs):
    """The Outlook page: debt-free dates, what a target date takes, what-ifs."""
    from financial_planner.outlook import build_outlook
    def num(v, lo=0, hi=10 ** 8):
        try:
            f = float(v)
            return f if lo <= f < hi else None
        except (TypeError, ValueError):
            return None
    try:
        months = min(max(int(target_months), 1), 600) if target_months else 36
    except (TypeError, ValueError):
        months = 36
    out = build_outlook(user, target_months=months, budget=num(budget), whatif_extra=num(extra_per_month) or 0.0,
                        whatif_lump=num(lump_sum) or 0.0)
    from django.utils import timezone
    from .debt_plan import realistic
    r = realistic(user, timezone.localdate(), out)
    real = ({"debt_free": f"{r['date']:%B %Y}" if r["date"] else "not within 40 years",
             "spare_per_month": r["spare"], "interest": r["interest"],
             "how": "each debt's own payment plus only the money really left at actual spending (none if short); "
                    "payments that end go to the budget and savings, not other debts"} if r else None)
    return {"ok": True, **out, "realistic": real,
            "note": "When saying when they'll be debt-free, give the Planner's date AND the realistic date, and why they differ."
                    + (" They're on DOUBLE MINIMUMS ('double'): the planner scenario is the Planner's own months. A card's 'doubling' "
                       "is part of its planned payment, never call it extra; only 'extra' is, and it goes to 'leftover_to'. "
                       "Other scenarios (goal, pay, pace) pay the highest rate first."
                       if out.get("double") else "")}


def get_savings_overview(user, **kwargs):
    """The Savings page: what goes into savings each month (emergency fund, RDs, chits, the
    savings part of premiums), each RD and chit in detail, insurance as long-term goals."""
    from financial_planner.day_views import local_now
    from financial_planner.investments import savings_overview
    return {"ok": True, **savings_overview(user, local_now(user).date()),
            "note": "Amounts are in each one's own currency; convert with get_exchange_rates before adding them up."}


def get_net_worth(user, **kwargs):
    """What you own minus what you owe: banks (latest statements), investments (own currency), debts, trend."""
    from financial_planner.views import net_worth
    return {"ok": True, **net_worth(user),
            "note": "Investments are in their own currency; convert with get_exchange_rates before adding them up."}


TOOL_HANDLERS = {
    "get_citizenship": get_citizenship, "add_trip": add_trip, "update_trip": update_trip,
    "get_daily_brief": get_daily_brief, "get_whole_picture": get_whole_picture, "get_encouragement": get_encouragement,
    "get_credit_score": get_credit_score, "add_credit_score": add_credit_score, "get_before_payday": get_before_payday, "get_card_status": get_card_status, "get_year_summary": get_year_summary, "get_transit": get_transit, "get_extra_paid": get_extra_paid, "add_extra_payment": add_extra_payment, "set_card_usage_plan": set_card_usage_plan, "get_bank_balance": get_bank_balance, "update_bank_balance": update_bank_balance,
    "calculate": calculate,
    "get_exchange_rates": get_exchange_rates,
    "get_cash_flow": get_cash_flow, "get_india_transfers": get_india_transfers,
    "get_debt_outlook": get_debt_outlook, "get_net_worth": get_net_worth, "get_savings_overview": get_savings_overview,
    "show_chart": show_chart, "plan_vacation": plan_vacation,
    "get_emergency_fund": get_emergency_fund, "get_invest_room": get_invest_room, "get_fund_screener": get_fund_screener,
    "check_premiums": check_premiums,
    "make_debt_plan": make_debt_plan, "get_forecast": get_forecast, "get_review": get_review, "resolve_review": resolve_review, "check_categories": check_categories, "accept_category_suggestions": accept_category_suggestions, "get_shortfall": get_shortfall, "fix_shortfall": fix_shortfall, "undo_shortfall_fix": undo_shortfall_fix,
    "get_pay_hours": get_pay_hours, "set_pay_hours": set_pay_hours,
    "get_my_day": get_my_day, "set_work_hours": set_work_hours, "add_time_goal": add_time_goal,
    "add_day_task": add_day_task, "plan_day": plan_day, "tick_slot": tick_slot, "log_smoke": log_smoke,
    "set_debt_order": set_debt_order,
    "get_debt_history": get_debt_history,
    "get_investments": get_investments, "update_investment_value": update_investment_value,
    "add_chit_payment": add_chit_payment,
    "list_goals": list_goals, "add_goal": add_goal, "add_to_goal": add_to_goal, "delete_goal": delete_goal,
    "plan_payoff": plan_payoff,
    "monthly_review": monthly_review,
    "get_alerts": get_alerts,
    "plan_card_payments": plan_card_payments,
    "plan_vs_actual": plan_vs_actual,
    "add_rule": add_rule, "list_rules": list_rules, "delete_rule": delete_rule,
    "set_budget": set_budget, "list_budgets": list_budgets, "delete_budget": delete_budget,
    "remember": remember, "forget": forget,
    "search_transactions": search_transactions,
    "get_card_spending": get_card_spending,
    "get_month_breakdown": get_month_breakdown,
    "get_next_month_plan": get_next_month_plan,
    "get_accounts_overview": get_accounts_overview,
    "get_upcoming_payments": get_upcoming_payments,
    "get_financial_summary": get_financial_summary,
    "list_expenses": list_expenses,
    "add_expense": add_expense,
    "update_expense": update_expense,
    "delete_expense": delete_expense,
    "delete_transactions": delete_transactions,
    "add_income": add_income,
    "add_debt": add_debt,
    "update_debt": update_debt,
    "delete_debt": delete_debt,
    "update_emergency_fund": update_emergency_fund,
    "add_checklist_item": add_checklist_item,
    "toggle_checklist_item": toggle_checklist_item,
    "delete_checklist_item": delete_checklist_item,
    "generate_checklist": generate_checklist,
    "rollover_month": rollover_month,
    "list_recurring_payments": list_recurring_payments,
    "add_recurring_payment": add_recurring_payment,
    "update_recurring_payment": update_recurring_payment,
    "delete_recurring_payment": delete_recurring_payment,
}

def set_theme(user, theme=None, **kwargs):
    """Dark or light. Nothing is stored here: the app switches on the device the
    user is asking from (App.js, handleAssistantActions)."""
    if theme not in ("dark", "light"):
        return {"ok": False, "message": "Say dark or light."}
    return {"ok": True, "message": f"Switched to {theme} mode."}


TOOL_HANDLERS["set_theme"] = set_theme

# Tools whose successful result should be surfaced to the frontend as an
# "action" (so the UI can show a toast / refresh the relevant screen).
MUTATING_TOOLS = {
    "add_extra_payment",
    "add_expense", "update_expense", "delete_expense", "delete_transactions",
    "add_income",
    "add_debt", "update_debt", "delete_debt",
    "update_emergency_fund",
    "add_checklist_item", "toggle_checklist_item", "delete_checklist_item",
    "generate_checklist", "rollover_month",
    "add_recurring_payment", "update_recurring_payment", "delete_recurring_payment",
    "add_rule", "delete_rule", "set_budget", "delete_budget", "remember", "forget",
    "update_investment_value", "add_chit_payment", "add_goal", "add_to_goal", "delete_goal",
    "set_pay_hours", "set_work_hours", "add_time_goal", "add_day_task", "plan_day", "tick_slot", "log_smoke", "set_debt_order",
    "fix_shortfall", "undo_shortfall_fix", "resolve_review", "accept_category_suggestions",
    "add_trip", "update_trip", "update_bank_balance", "set_card_usage_plan", "add_credit_score",
    "set_theme",
}


# ─────────────────────────────────────────────
# Tool schemas (Claude tool-use format)
# ─────────────────────────────────────────────

TOOL_SCHEMAS = [
    {
        "name": "set_theme",
        "description": ("Switch the app between dark and light mode on the device the user is on, straight away "
                        "('dark mode', 'make it white'). Nothing else about the app's look can be changed: say so if asked."),
        "input_schema": {"type": "object", "properties": {"theme": {"type": "string", "enum": ["dark", "light"]}},
                         "required": ["theme"]},
    },
    {
        "name": "get_my_day",
        "description": ("My day: today's and tomorrow's dates (the user's local time), today's and tomorrow's plans "
                        "(time slots, ticked or not), this and next week's working hours, tomorrow's work, goals with "
                        "progress, tasks, and whether it's time to set next week's hours or plan tomorrow."),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "set_work_hours",
        "description": "Save a week's working hours. days maps weekdays to 'HH:MM-HH:MM' (24-hour) or 'off'; days left out are off.",
        "input_schema": {"type": "object", "properties": {
            "days": {"type": "object", "description": "e.g. {'mon': '09:00-17:00', 'tue': '12:00-20:00', 'sat': 'off'}"},
            "week": {"type": "string", "enum": ["this", "next"], "description": "Default next (asked on Sundays)."}},
            "required": ["days"]},
    },
    {
        "name": "add_time_goal",
        "description": "A goal that needs time regularly, e.g. 'study for AZ-900, an hour a day until Jan 15'. It's put into each day's plan.",
        "input_schema": {"type": "object", "properties": {
            "name": {"type": "string"}, "minutes_per_day": {"type": "integer"},
            "deadline": {"type": "string", "description": "YYYY-MM-DD, optional"},
            "when": {"type": "string", "enum": ["any", "morning", "evening"]}},
            "required": ["name"]},
    },
    {
        "name": "add_day_task",
        "description": "Something to do on a day, with roughly how long it takes; at only if it has a set time (e.g. an appointment).",
        "input_schema": {"type": "object", "properties": {
            "title": {"type": "string"}, "date": {"type": "string", "description": "YYYY-MM-DD"},
            "minutes": {"type": "integer"}, "at": {"type": "string", "description": "HH:MM, optional"}},
            "required": ["title", "date"]},
    },
    {
        "name": "plan_day",
        "description": ("Build a day's plan in time slots: wake-up routine, work, the goals and that day's tasks. Uses the "
                        "week's working hours unless work_start/work_end or working=false are given. Replans if one exists."),
        "input_schema": {"type": "object", "properties": {
            "date": {"type": "string", "description": "YYYY-MM-DD"}, "wake_time": {"type": "string"},
            "bed_time": {"type": "string"}, "working": {"type": "boolean"},
            "work_start": {"type": "string"}, "work_end": {"type": "string"}},
            "required": ["date"]},
    },
    {
        "name": "set_debt_order",
        "description": ("Mark urgent debts, paid first in the order given ('pay my friend's loan first, then RBC 2K'); "
                        "the rest stay highest interest first. Give ALL the urgent ones each time (it replaces the list); "
                        "no names clears them. The checklist's extra payment and payoff plans follow it."),
        "input_schema": {"type": "object", "properties": {
            "names": {"type": "array", "items": {"type": "string"}, "description": "Debts in order, first = first."}}},
    },
    {
        "name": "get_whole_picture",
        "description": ("The user's whole situation in one call: actual spending for the last few months (by category, "
                        "the usual monthly average, what goes on themselves), the Planner's income, bills, debt payments "
                        "and savings (protected - never suggest cutting them), cards and usage, bank balance and the "
                        "tightest point coming up, emergency fund and goals, what you know about the user, and what "
                        "you've noticed. Use it for open questions and advice: 'what should I cut?', 'where can I free "
                        "up money?', 'am I doing okay?', 'can I afford X?', 'help me decide', 'how's my money?'."),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_daily_brief",
        "description": ("One call for a morning brief: today's plan and tasks (user's local time), bills due this month, "
                        "bank balance and what's available, credit card balances and usage against this month's usage target, alerts, and citizenship days / next trip. Use for 'good morning', "
                        "'brief me', 'what's on today?', 'what do I need to know?'."),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_cash_flow",
        "description": ("The Cash flow page: the bank balance day by day from today's balance (pay in, bills out on "
                        "their dates), and paycheque by paycheque - balance before and after each pay, the lowest point "
                        "until the next pay, what's left before the next pay, and safe to spend from each paycheque "
                        "(looks 6 months ahead, adds up), plus the tightest point. Use for 'leftover before each "
                        "paycheque', 'how much can I spend', 'will I run short', 'balance on Jan 20', any date range up "
                        "to a year. include_days adds the day-by-day list."),
        "input_schema": {"type": "object", "properties": {
            "from_date": {"type": "string", "description": "YYYY-MM-DD; default today (earlier dates are treated as today)"},
            "to_date": {"type": "string", "description": "YYYY-MM-DD; up to a year ahead"},
            "days": {"type": "integer", "description": "Instead of to_date: how many days ahead (7-366)"},
            "keep_at_least": {"type": "number", "description": "A cushion in CAD to keep in the bank"},
            "balance": {"type": "number", "description": "Today's bank balance in CAD, if the user just said it"},
            "include_days": {"type": "boolean", "description": "Also list every payment and the running balance"},
            "what_if": {"type": "array", "description": (
                "Try changes without saving them, e.g. no tips while on vacation: [{name: 'tips', from: '2027-08-29', "
                "to: '2027-09-15'}], or rent at 1200 from March: [{name: 'rent', from: '2027-03-01', amount: 1200}]. "
                "name matches a payment's or paycheque's label; amount 0 or left out = it doesn't happen. Every "
                "figure (balances, safe to spend) is worked out again with them."),
                "items": {"type": "object", "properties": {
                    "name": {"type": "string"}, "from": {"type": "string", "description": "YYYY-MM-DD"},
                    "to": {"type": "string", "description": "YYYY-MM-DD"},
                    "amount": {"type": "number", "description": "New amount in CAD; 0 or left out to drop it"}},
                    "required": ["name"]}}}},
    },
    {
        "name": "get_india_transfers",
        "description": ("The Transfers to India card: every monthly payment in rupees (RDs, chits, insurance, bills, "
                        "loans) grouped into one or two international transfers a month, each on a payday early enough "
                        "to arrive before it's due, with the rupee total, about how much CAD, the share of that "
                        "paycheque, and which is recommended."),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_debt_outlook",
        "description": ("The Outlook page: when each debt and all debts will be paid off, total interest, what it takes "
                        "to be debt-free by a target, and what-ifs (extra each month, a lump sum, a monthly budget)."),
        "input_schema": {"type": "object", "properties": {
            "budget": {"type": "number", "description": "Monthly amount in CAD for all debts"},
            "target_months": {"type": "integer", "description": "Debt-free in this many months"},
            "extra_per_month": {"type": "number"}, "lump_sum": {"type": "number"}}},
    },
    {
        "name": "get_savings_overview",
        "description": ("The Savings page: how much goes into savings each month and where (emergency fund, RDs, chits, "
                        "the savings part of insurance premiums), each RD's and chit's paid-in, interest and maturity, "
                        "and insurance policies as long-term goals, with the share of income saved."),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_net_worth",
        "description": "Net worth: bank balances, investments (each in its own currency), debts, and the monthly trend.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_before_payday",
        "description": ("What has to be paid before the next paycheque: this month's unpaid payments and next month's "
                        "planned ones, card payments by their due date, the "
                        "total, the payday, and the bank's available money. Use for 'what do I need before payday', "
                        "'can I cover next month's bills', and near the end of the month."),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_credit_score",
        "description": ("The credit scores the user entered (Equifax via Borrowell, TransUnion via Credit Karma), the change "
                        "since the last one, card usage now, cards over 90%, and an outlook: the month their card plan gets "
                        "usage under 90/70/50/30% and a rough score range about a month later. Ranges are estimates."),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "add_credit_score",
        "description": "Save a credit score the user read in Borrowell (equifax) or Credit Karma (transunion).",
        "input_schema": {"type": "object", "properties": {
            "bureau": {"type": "string", "enum": ["equifax", "transunion"]},
            "score": {"type": "integer"},
            "as_of": {"type": "string", "description": "ISO date the score is from; defaults to today."}},
            "required": ["bureau", "score"]},
    },
    {
        "name": "get_encouragement",
        "description": ("Short lines and practical tips to keep going: topic 'smoking' (a craving), 'drinking' (wanting a drink), "
                        "'mind' (stressed, low, anxious, lonely) or 'life' (motivation, habits). Includes the smoke-free streak. "
                        "Use when the user wants motivation, a quote, or says they want to smoke or drink or feel low."),
        "input_schema": {"type": "object", "properties": {
            "topic": {"type": "string", "enum": ["smoking", "drinking", "mind", "life"]}}},
    },
    {
        "name": "get_extra_paid",
        "description": ("'Did I pay extra this month?': per card (and loan) this month, what the Planner planned, what was "
                        "paid (ticked at the amount paid, plus extra payments), the extra over the plan, still to pay, and "
                        "whether it shows on the bank statements; plus the extra paid each month this year."),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "add_extra_payment",
        "description": ("The user paid extra on a card or loan outside the Planner's payments ('I paid $100 extra on Scotia'): "
                        "records it and lowers that debt's balance now. Not for a planned payment: tick that instead. "
                        "paid_on: YYYY-MM-DD if not today."),
        "input_schema": {"type": "object", "properties": {
            "debt": {"type": "string"}, "amount": {"type": "number"}, "paid_on": {"type": "string"},
            "note": {"type": "string"}}, "required": ["debt", "amount"]},
    },
    {
        "name": "get_card_status",
        "description": ("Credit cards now: each card's balance, limit and usage %, all cards together, the monthly usage "
                        "plan (targets by month) and how much must come off the cards to be under this month's target. "
                        "months: each planned month with interest included (this month's interest is already in the Planner "
                        "balances; each later month adds interest_added) and pay_off for that month. Use months for any "
                        "'how much in January / February' answer instead of working it out. "
                        "this_month_end: the balance the cards end this month at by the Planner, what's paid and still "
                        "to pay, and the change from last month's statements. "
                        "with_usual_spending: this month and next with the usual card spending added (from each card's last "
                        "statements): the likely usage, and warnings where it goes over the target. "
                        "statements_closing: each card's next statement date (an estimate), its likely usage that day (planned "
                        "payments, interest and usual spending counted), and to_target: how much MORE than planned to pay by "
                        "pay_by to be at the target when it's reported (0 = on track)."),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "set_card_usage_plan",
        "description": ("Save monthly targets for total card usage, e.g. 'December 90%, January 85%, February 80%' -> "
                        "{\"2026-12\": 90, \"2027-01\": 85, \"2027-02\": 80}. A target of 0 removes that month. "
                        "'Start at 90% and go 3% lower every month, stop at 30%' -> rule {start: 90, step: 3, floor: 30}: "
                        "the plan then works out every month by itself (preferred over step_down; months set with targets "
                        "override it). '5% less every month from 90%' for a fixed few months -> step_down {start: 90, step: 5}. "
                        "strategy: how the Planner pays the cards beyond the minimums: 'avalanche' (all the surplus to the "
                        "highest-rate card), 'usage' (enough on each card to be under that month's target) or "
                        "'double' (every card pays twice its bank minimum, never less than double_base, default $100; what the usage plan would have paid the "
                        "cards that month beyond that goes to one debt that isn't a card, leftover_debt, default the "
                        "highest-rate one; with no usage target that month, all that's left over; EMIs keep their own payments)."),
        "input_schema": {"type": "object", "properties": {
            "targets": {"type": "object", "description": "Month (YYYY-MM) -> target percent",
                        "additionalProperties": {"type": "number"}},
            "step_down": {"type": "object", "properties": {
                "start": {"type": "number", "description": "This month's target %"},
                "step": {"type": "number", "description": "How much lower each month, in %"},
                "months": {"type": "integer", "description": "How many months (default 6)"}}},
            "rule": {"type": "object", "properties": {
                "start": {"type": "number", "description": "This month's target %"},
                "step": {"type": "number", "description": "How much lower each month, in %"},
                "floor": {"type": "number", "description": "Where it stops, in % (0 = until paid off; default 30)"}}},
            "strategy": {"type": "string", "enum": ["avalanche", "usage", "double"]},
            "leftover_debt": {"type": "string", "description": "With strategy 'double': the debt that gets the leftover, by name"},
            "double_base": {"type": "number", "description": "With strategy 'double': the least each card pays, in CAD (0 = none)"}}},
    },
    {
        "name": "get_bank_balance",
        "description": "The user's bank accounts: typed-in balance, estimate since then, overdraft and available (balance + overdraft).",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "update_bank_balance",
        "description": ("Save the bank balance the user reads from their bank app ('CIBC has $1,240 now'). Negative if overdrawn. "
                        "account: name, needed only if they have more than one bank account. overdraft: only if they give it."),
        "input_schema": {"type": "object", "properties": {
            "balance": {"type": "number"}, "account": {"type": "string"}, "overdraft": {"type": "number"}},
            "required": ["balance"]},
    },
    {
        "name": "get_citizenship",
        "description": ("The user's Canadian citizenship record: days in Canada counted toward 1,095 (last 5 years, "
                        "half days before PR up to 365), earliest date they could apply, trips outside Canada, days "
                        "per country, and gaps in their address or work/study history. Use for 'when can I apply for "
                        "citizenship?', 'how many days have I been out of Canada?'. Remind them IRCC's calculator decides. "
                        "If they lived in Canada as a student or worker before PR and half_day_permits_entered is false, "
                        "tell them to add those permit dates (Citizenship > Before PR): each day counts as half, up to 365."),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "add_trip",
        "description": ("Save a trip outside Canada, past or planned: 'flying to India on the 15th, back Jan 5'. "
                        "left = the day they leave Canada, returned = the day they land back (omit if unknown)."),
        "input_schema": {"type": "object", "properties": {
            "left": {"type": "string", "description": "YYYY-MM-DD"},
            "returned": {"type": "string", "description": "YYYY-MM-DD, or omit if not known yet"},
            "destination": {"type": "string", "description": "Country (or countries)"},
            "reason": {"type": "string", "enum": ["vacation", "family", "work", "study", "other"]},
            "notes": {"type": "string"}},
            "required": ["left", "destination"]},
    },
    {
        "name": "update_trip",
        "description": ("Change a saved trip, usually to add the return date ('I'm back from India'). Finds the trip "
                        "by its departure date (left) or the latest one to that destination."),
        "input_schema": {"type": "object", "properties": {
            "destination": {"type": "string"}, "left": {"type": "string", "description": "YYYY-MM-DD the trip started"},
            "returned": {"type": "string", "description": "YYYY-MM-DD back in Canada"},
            "new_left": {"type": "string", "description": "YYYY-MM-DD, to fix the departure date"}}},
    },
    {
        "name": "log_smoke",
        "description": "The user's smoke-free tracker: 'I didn't smoke today' (smoked=false) or 'I smoked' (smoked=true). Be encouraging either way.",
        "input_schema": {"type": "object", "properties": {
            "smoked": {"type": "boolean"}, "date": {"type": "string", "description": "YYYY-MM-DD; default today"}},
            "required": ["smoked"]},
    },
    {
        "name": "tick_slot",
        "description": "Mark a slot in a day's plan done (or not), e.g. 'I finished studying'.",
        "input_schema": {"type": "object", "properties": {
            "title": {"type": "string"}, "date": {"type": "string", "description": "YYYY-MM-DD; default today"},
            "done": {"type": "boolean"}},
            "required": ["title"]},
    },
    {
        "name": "get_debt_history",
        "description": (
            "How card and loan balances have moved over time: each card statement (closing balance, paid, spent, "
            "interest) and payments made since the last statement, plus every change to the Planner balance with "
            "the reason (payment ticked, monthly interest, statement). Use for 'has my RBC gone down?', 'how much "
            "interest did CIBC charge this year?', 'how has my education loan changed?'. Give name for one debt."
        ),
        "input_schema": {"type": "object", "properties": {
            "name": {"type": "string", "description": "Debt name or part of it; leave out for all active debts."},
            "months": {"type": "integer", "description": "How far back, default 12."}}},
    },
    {
        "name": "plan_vacation",
        "description": ("Plan a vacation money-wise: trip cost (return tickets, spending there per day, 10% extras), "
                        "bills due back home in Canada while away vs paycheques, what the emergency fund accounts (where "
                        "the user saves for trips) hold on the day they leave and after the trip, the citizenship-date "
                        "effect, and suggestions. Fares/daily costs are typical estimates unless the user gives theirs. "
                        "Destinations: India (and Indian cities), US, UK, Europe, UAE, Mexico, Caribbean, Philippines, "
                        "Southeast Asia, Australia, within Canada. Draws a cost chart."),
        "input_schema": {"type": "object", "properties": {
            "destination": {"type": "string", "description": "Country or city, e.g. 'India' or 'Kochi'."},
            "start": {"type": "string", "description": "Leaving date, YYYY-MM-DD."},
            "end": {"type": "string", "description": "Return date, YYYY-MM-DD."},
            "travellers": {"type": "integer", "description": "How many people (default 1)."},
            "ticket_per_person": {"type": "number", "description": "The user's real return fare per person in CAD, if given."},
            "daily_budget": {"type": "number", "description": "The user's spending per day there (whole group), if given."},
            "daily_currency": {"type": "string", "enum": ["CAD", "INR", "USD", "EUR", "GBP", "AED", "AUD"]},
            "unpaid": {"type": "boolean", "description": "True if the time off is unpaid (paycheques are cut for the "
                                                          "days away). Leave it out to use what the user told Aurora before."},
            "leave_out": {"type": "array", "items": {"type": "string"},
                          "description": "Names of bills to leave out of THIS PLAN ONLY (e.g. ['transit pass', "
                                         "'education loan'], or 'fund deposits' to pause the deposits into the "
                                         "emergency fund accounts). The Planner is not changed."},
            "change_bills": {"type": "array", "description": (
                "Change what a bill costs in THIS PLAN ONLY (while away and the two weeks back). name: a bill's or "
                "debt's name, or 'credit cards' for every card payment; amount: a number in CAD, or 'minimum' for a "
                "debt's minimum payment. The Planner is not changed."),
                "items": {"type": "object", "properties": {
                    "name": {"type": "string"}, "amount": {"type": ["number", "string"]}}, "required": ["name", "amount"]}},
            "extra_costs": {"type": "array", "description": "Costs the user adds to the trip (visa, gifts, a wedding, insurance).",
                            "items": {"type": "object", "properties": {
                                "label": {"type": "string"}, "amount": {"type": "number", "description": "CAD"}},
                                "required": ["label", "amount"]}}},
            "required": ["destination", "start", "end"]},
    },
    {
        "name": "make_debt_plan",
        "description": ("Build a full debt payoff plan in the user's own order and show it as a professional card "
                        "under the reply: key numbers, the first debt's balance chart (minimums only vs the plan), "
                        "each debt's payoff date, milestones (debts finishing and their payments rolling into the "
                        "plan), and what $50/$100/$200/$300 extra a month would do. Every debt keeps its minimum; "
                        "from `start` the extra goes to `first`, then the next debt. Use it whenever the user asks "
                        "for a plan to pay off a debt or debts in an order or from a month ('minimums to the cards, "
                        "the rest to the education loan from August'). Read-only: it never changes the Planner."),
        "input_schema": {"type": "object", "properties": {
            "first": {"type": "array", "items": {"type": "string"},
                      "description": "The debt(s) that get the extra first, in order, e.g. ['Education Loan']."},
            "start": {"type": "string", "description": "YYYY-MM the plan starts (default this month)."},
            "extra": {"type": "number", "description": "Extra a month on top of all minimums, from `start`. Leave out "
                                                       "to use the spare money the app calculates (none if they're short). "
                                                       "Never add the payments of debts that finish (an EMI, a loan): "
                                                       "the plan rolls those in by itself in the month they end."},
            "steps": {"type": "array", "description": (
                "When the extra changes later because money that ISN'T a debt payment frees up (an RD or chit "
                "that matures, a savings payment that ends, a raise): each step is the new extra a month from "
                "that month, e.g. [{'from': '2027-03', 'extra': 237.74}]. Freed-up debt payments still roll in "
                "on their own: don't count them here either."),
                "items": {"type": "object", "properties": {
                    "from": {"type": "string", "description": "YYYY-MM"},
                    "extra": {"type": "number", "description": "The extra a month from then on"}},
                    "required": ["from", "extra"]}}},
            "required": ["first"]},
    },
    {
        "name": "show_chart",
        "description": ("Draw a chart under the reply, built from the app's own figures. Use it when the user asks for "
                        "a chart, graph or trend, or when a picture makes the answer clearer (a trend over months, a "
                        "payoff path, spending by category). Kinds: spending_by_month (statements, `months` back, "
                        "default 6), spending_by_category (`month` YYYY-MM or 'last'), debts (owed per debt now), "
                        "debt_payoff (total debt until debt-free by the Planner), card_usage (card plan usage % and "
                        "targets), cash_flow (bank balance day by day, `days` ahead, default 60), emergency_fund (fund "
                        "growing to its target), net_worth (by month), category_by_month (one `category`'s spending, "
                        "bank and cards, `months` back, default 12), matching_by_month (money out to anything whose "
                        "statement name contains `text`, e.g. 'remitly' or 'wise' for money sent abroad, whatever it was "
                        "saved as; `months` back, default 12), cards_under_90 (each card's usage next month after the "
                        "Planner's payment and with the extra that gets it under 90%, with the 90% line), "
                        "debt_plan (one `debt`'s balance month by month: its minimum only vs `extra` a month on top "
                        "from `start` YYYY-MM; its payoff dates and interest saved come back in chart.plan). "
                        "At most 3 charts per reply."),
        "input_schema": {"type": "object", "properties": {
            "kind": {"type": "string", "enum": ["spending_by_month", "spending_by_category", "debts", "debt_payoff",
                                                "card_usage", "cash_flow", "emergency_fund", "net_worth",
                                                "category_by_month", "matching_by_month", "cards_under_90",
                                                "debt_plan"]},
            "debt": {"type": "string", "description": "debt_plan: the debt's name, e.g. 'Education Loan'."},
            "start": {"type": "string", "description": "debt_plan: YYYY-MM the extra starts (default this month)."},
            "extra": {"type": "number", "description": "debt_plan: extra a month on top of the minimum (default 100)."},
            "category": {"type": "string", "description": "category_by_month: the category's name, e.g. 'Food & Dining'."},
            "text": {"type": "string", "description": "matching_by_month: part of the statement name, e.g. 'remitly'."},
            "month": {"type": "string", "description": "spending_by_category: YYYY-MM, or 'last' for last month."},
            "months": {"type": "integer", "description": "spending_by_month / category_by_month / matching_by_month: months back (2-12)."},
            "days": {"type": "integer", "description": "cash_flow: days ahead (14-180)."}},
            "required": ["kind"]},
    },
    {
        "name": "get_emergency_fund",
        "description": ("The emergency fund: balance, target, still needed, the accounts that make it up, the monthly "
                        "average, and forecast: the date it's full going by the Planner's real deposit dates and the "
                        "bonus paycheque transfers. Use it for any emergency fund question."),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_invest_room",
        "description": ("How much is free to invest each month after the plan (the Invest page): the Planner's and the "
                        "statements' left over, the safe figure, the emergency fund and high-rate debts worth weighing "
                        "first. General information only: never say what to buy."),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_fund_screener",
        "description": ("The fund screener: funds and stocks the user is watching, each with its past returns (1, 3, 5 "
                        "years), yearly swings, worst drop, payout yield and a Low/Medium/High risk level measured from "
                        "past prices. Past data only, never a recommendation."),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_review",
        "description": ("The Review list (Accounts → Review): expenses/income entered twice (typed in and also on a "
                        "statement; the statement's copy is kept), statement rows marked 'Already recorded' whose entry "
                        "is gone (money not counted), and merchants to sort - expenses from statements left as 'Other', "
                        "and money out of a bank account that wasn't saved as anything - grouped by merchant across "
                        "all months, plus whether statements-only is on."),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "check_categories",
        "description": ("Go through every merchant on the statements: suggest a category for each one left as 'Other', "
                        "and flag merchants filed under a clearly wrong category. Uses AI, so only when the user asks to "
                        "check, fix or sort their categories. Changes nothing: summarise what it found and ask before "
                        "accept_category_suggestions."),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "accept_category_suggestions",
        "description": ("Apply the waiting category suggestions (from get_review / check_categories): every one, or only "
                        "the merchants listed. Each becomes a rule, so future statements follow it. Only after the user "
                        "says yes."),
        "input_schema": {"type": "object", "properties": {
            "merchants": {"type": "array", "items": {"type": "string"},
                          "description": "Only these merchant names. Leave out for all of them."}}},
    },
    {
        "name": "resolve_review",
        "description": ("Act on one Review item, only after the user says what to do: remove_expenses / remove_income "
                        "(ids = the duplicates' 'remove' ids), not_duplicate (merchant = the item's key), count (ids = "
                        "statement rows to save as spending, with a category), categorize (merchant + category: a rule "
                        "for every past and future row; ids too), not_spending (merchant: own money moving; ids), leave "
                        "(ids: fine as they are)."),
        "input_schema": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["remove_expenses", "remove_income", "not_duplicate", "count",
                                                  "categorize", "not_spending", "leave"]},
            "ids": {"type": "array", "items": {"type": "integer"}},
            "category": {"type": "string"}, "merchant": {"type": "string"},
            "remember": {"type": "boolean", "description": "Make a rule for future statements (default true)"}},
            "required": ["action"]},
    },
    {
        "name": "get_pay_hours",
        "description": ("Hourly pay: each paycheque's planned (usual), expected (from the hours typed per week) and "
                        "actual (statement deposit) amount, the same by month for all income, which one the Planner "
                        "runs on (setup.source), and next month's money left. Use for 'what will my pay be', "
                        "'how did my income compare'. Take-home per hour is an estimate after tax."),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "set_pay_hours",
        "description": ("Save the hours the user says they'll work (or worked) in a week, for their pay estimate: 'I'm "
                        "working 32 hours next week'. A total for a 2-week paycheque ('72 hours this pay'): send "
                        "both of its weeks with half each. For shift times in My day use set_work_hours instead. source "
                        "switches the Planner between planned and expected pay: only when the user asks. If the result's "
                        "source is planned, say the Planner still runs on the usual pay."),
        "input_schema": {"type": "object", "properties": {
            "weeks": {"type": "array", "items": {"type": "object", "properties": {
                "week_of": {"type": "string", "description": "YYYY-MM-DD, any day in that week"},
                "hours": {"type": ["number", "null"], "description": "null clears it (usual pay)"}},
                "required": ["week_of", "hours"]}},
            "source": {"type": "string", "enum": ["planned", "expected"]},
            "income": {"type": "string", "description": "Which income, if more than one is hourly"}}},
    },
    {
        "name": "get_forecast",
        "description": ("The Forecast: month by month for the next 12 months and year by year for the next 5 years - "
                        "pay in, bills, debt payments, savings/investments, sent to India (CAD), the Canadian bank "
                        "balance at the end and its lowest point, debt left, the biggest payments of each year, and "
                        "the India account in rupees (transfers in, payments out, RD/FD/chit payouts, OD interest, "
                        "balance, over the OD limit?). Plus milestones (debts paid off, loans ending, maturities, "
                        "trips). Flat: today's pay and bills plus known changes. when = 'YYYY-MM' or 'YYYY' for one row. "
                        "Use for 'what will I pay in 2028', 'my India balance in March', 'when am I debt free'."),
        "input_schema": {"type": "object", "properties": {
            "when": {"type": "string", "description": "YYYY-MM (next 12 months) or YYYY (next 5 years); leave out for all"}}},
    },
    {
        "name": "get_shortfall",
        "description": ("Will the bank balance go below zero in the next 45 days ('what if I don't have enough next "
                        "month?', 'will I run short?')? Gives the date, what causes it and the gap, and ways to cover "
                        "it, each tried on a copy of the cash flow: pay only the card minimums that month, pause the "
                        "emergency fund deposits, pay a bill on the next payday, all together, or move money from the "
                        "emergency fund (the user does that transfer). Each says how much it frees (how much the lowest balance rises, which is what decides if it's enough) and pays_less (how much less goes out that month); they differ when the low point moves to another day, so quote both and never call 'frees' the amount saved. "
                        "Also lists one-month changes already saved. Give left/returned to try a vacation before "
                        "booking it (no income for those days)."),
        "input_schema": {"type": "object", "properties": {
            "left": {"type": "string", "description": "YYYY-MM-DD, a trip to try"},
            "returned": {"type": "string", "description": "YYYY-MM-DD"},
            "destination": {"type": "string"}}},
    },
    {
        "name": "fix_shortfall",
        "description": ("Save the option(s) the user picked from get_shortfall, for that month only: pass its month "
                        "and changes exactly as get_shortfall gave them. Only after the user picks one."),
        "input_schema": {"type": "object", "properties": {
            "month": {"type": "string", "description": "YYYY-MM"},
            "changes": {"type": "array", "items": {"type": "object", "properties": {
                "kind": {"type": "string", "enum": ["cards_minimum", "pause_fund", "move_bill"]},
                "recurring_item_id": {"type": "integer"}, "day": {"type": "integer"}}, "required": ["kind"]}}},
            "required": ["month", "changes"]},
    },
    {
        "name": "undo_shortfall_fix",
        "description": "Put a month back as the Planner plans it: removes its one-month changes (one kind, or all).",
        "input_schema": {"type": "object", "properties": {
            "month": {"type": "string", "description": "YYYY-MM; leave out for every month"},
            "kind": {"type": "string", "enum": ["cards_minimum", "pause_fund", "move_bill"]}}},
    },
    {
        "name": "check_premiums",
        "description": ("Check that each insurance premium, RD instalment and investment-account deposit was really "
                        "paid, against the imported bank and card statements (rupee ones against Transfers to India). "
                        "Each due date is paid, different (paid another amount), missing, or waiting (no statement "
                        "covers it yet). Reads only."),
        "input_schema": {"type": "object", "properties": {
            "months": {"type": "integer", "description": "How many months back (1-12, default 6)."}}},
    },
    {
        "name": "get_investments",
        "description": (
            "The user's investments: insurance policies (cash value, surrender value, paid so far, and for policies "
            "with their plan data: projections at each return, age the fund would run out, total premiums, "
            "statement years), chits, recurring and fixed deposits, and investment accounts (e.g. a Wealthsimple "
            "TFSA: deposits, value, growth, TFSA/FHSA/RRSP room left, and holdings with each fund's target %, price, "
            "1-year return, payout yield and risk from past prices). Amounts in each one's own currency. "
            "Give name for one."
        ),
        "input_schema": {"type": "object", "properties": {"name": {"type": "string", "description": "Name or part of it."}}},
    },
    {
        "name": "update_investment_value",
        "description": "Set a new cash value (insurance) or balance (RD/FD/investment account) from a statement or the provider's app, in its own currency.",
        "input_schema": {"type": "object", "properties": {
            "name": {"type": "string"}, "value": {"type": "number"},
            "date": {"type": "string", "description": "YYYY-MM-DD the value is from; defaults to today."}},
            "required": ["name", "value"]},
    },
    {
        "name": "add_chit_payment",
        "description": "Log a chit instalment actually paid (they vary each month), in the chit's currency.",
        "input_schema": {"type": "object", "properties": {
            "name": {"type": "string"}, "amount": {"type": "number"},
            "date": {"type": "string", "description": "YYYY-MM-DD; defaults to today."}, "note": {"type": "string"}},
            "required": ["name", "amount"]},
    },
    {
        "name": "list_goals",
        "description": "Savings goals (Planner > Savings): target, saved, what's left, and what to put aside a month to make the date. CAD.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "add_goal",
        "description": "Add a savings goal, e.g. 'save $3,000 for a trip home by June'.",
        "input_schema": {"type": "object", "properties": {
            "name": {"type": "string"}, "target": {"type": "number"},
            "target_date": {"type": "string", "description": "YYYY-MM-DD, optional."},
            "saved": {"type": "number", "description": "Already saved, optional."}},
            "required": ["name", "target"]},
    },
    {
        "name": "add_to_goal",
        "description": "Put money aside for a goal ('add $200 to the trip'); a negative amount takes some out.",
        "input_schema": {"type": "object", "properties": {"name": {"type": "string"}, "amount": {"type": "number"}},
                         "required": ["name", "amount"]},
    },
    {
        "name": "delete_goal",
        "description": "Remove a savings goal. Only when the user clearly asks to delete or remove it.",
        "input_schema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
    },
    {
        "name": "plan_payoff",
        "description": (
            "Plan paying off chosen debts using the user's Planner balances (their own current figures), "
            "interest included, highest rate first. Use it for 'clear X and Y by January', 'how long to pay off "
            "my cards with $500 extra', 'how much a month to be debt-free by June'. by: what a month clears "
            "them by that month. monthly or extra: how long that amount takes. Gives the monthly amount, the "
            "month each debt is cleared, interest, this month's split, and the other debts' minimums still due."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "debts": {"type": "array", "items": {"type": "string"},
                          "description": "Debt names (or part of them) as in Planner, e.g. ['CIBC', 'RBC 2K']. Leave out for all debts."},
                "by": {"type": "string", "description": "Target month, YYYY-MM, e.g. '2027-01'."},
                "monthly": {"type": "number", "description": "Total a month for these debts."},
                "extra": {"type": "number", "description": "Amount a month on top of these debts' minimums."},
            },
        },
    },
    {
        "name": "get_exchange_rates",
        "description": (
            "Today's exchange rates (the same live rates the app shows), with CAD as the base: for each currency "
            "how many units 1 CAD buys and how many CAD 1 unit costs. Optionally converts an amount between two "
            "currencies. Use it for any question about exchange rates or converting money (e.g. 'how much is "
            "50,000 rupees in dollars?', 'what's the rupee rate today?'); never use rates from memory."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "currencies": {"type": "array", "items": {"type": "string"},
                               "description": "Currency codes, e.g. ['INR', 'USD']. Leave out for the usual ones."},
                "amount": {"type": "number", "description": "An amount to convert."},
                "from_currency": {"type": "string", "description": "The amount's currency, e.g. 'INR'."},
                "to_currency": {"type": "string", "description": "Convert into this currency, e.g. 'CAD'."},
            },
        },
    },
    {
        "name": "calculate",
        "description": (
            "Exact arithmetic. Use it for EVERY total, difference, average, percentage or other sum you put in "
            "a reply (e.g. adding up several payments, balance minus spending, monthly x 12) instead of working "
            "it out yourself. Put in the exact amounts from tool results. Its result can be stated in the reply."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"expression": {"type": "string", "description": "e.g. '107 + 250.50 + 49.99' or '(1374.46 - 107) / 2'"}},
            "required": ["expression"],
        },
    },

    {
        "name": "monthly_review",
        "description": (
            "Numbers for a monthly review: income, spending, savings and savings rate vs the previous month, "
            "interest and fees paid, the biggest changes by category and merchant, top merchants, and current "
            "alerts. Use for 'how did October go?', 'review my month', 'compare with last month'."
        ),
        "input_schema": {"type": "object", "properties": {
            "month": {"type": "string", "description": "YYYY-MM. Omit for the latest month with transactions."}}},
    },
    {
        "name": "get_alerts",
        "description": (
            "Things worth the user's attention: subscriptions/bills that went up, new recurring charges, possible "
            "double charges, bank/card fees, cards near or over their limit, card payments due soon, chequing "
            "accounts that may not cover upcoming pre-authorized debits before payday, and budgets near or over."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "plan_vs_actual",
        "description": (
            "Compare the user's PLANNED payments and income (Planner checklist/recurring, rough amounts they "
            "typed in) with what ACTUALLY happened on their statements for a month: each planned item with the "
            "real amount paid, the difference and the matching transactions (or 'not found'), plus actual total "
            "income and spending. Use for 'did I pay everything?', 'what did my bills really cost?', "
            "'planned vs actual'."
        ),
        "input_schema": {"type": "object", "properties": {
            "month": {"type": "string", "description": "YYYY-MM. Omit for the latest month with transactions."}}},
    },
    {
        "name": "plan_card_payments",
        "description": (
            "A credit-card payoff plan from the cards' Planner balances (the same as the Planner), interest rates, "
            "minimums and due dates, with each month's balance (month_by_month: what's paid and what's owed after, per card): "
            "what to pay on each card this month, how much clears each card (and avoids interest), months to "
            "debt-free and interest paid vs paying minimums only. With monthly_budget, plans for that amount; "
            "without, shows minimums + $200 / $500 / $1000."
        ),
        "input_schema": {"type": "object", "properties": {
            "monthly_budget": {"type": "number", "description": "Total the user can put toward cards each month."}}},
    },
    {
        "name": "add_rule",
        "description": (
            "Save a tidy-up rule for anything whose description mentions `match`: rename it, set its category, "
            "and/or mark it as the user's own money moving between their accounts (treat_as 'transfer', e.g. "
            "'Wealthsimple is my own account' - matching expense/income entries are removed since they weren't "
            "spending), as real spending (treat_as 'spending'), or as a roommate/friend paying their share of "
            "shared bills (treat_as 'shared', match their name as it appears in e-transfers), or as a shared bill "
            "the user pays in full and roommates pay back (treat_as 'bill', e.g. rent, utilities), or as money from a friend "
            "that isn't income (treat_as 'friend', match their name as it appears in e-transfers; with statements only, every other "
            "deposit counts as income). Applies to everything already imported and to "
            "future imports. Use one of the app's categories."
        ),
        "input_schema": {"type": "object", "properties": {
            "match": {"type": "string", "description": "Text to look for, e.g. 'tim hortons', 'wealthsimple', 'AMZN'."},
            "rename_to": {"type": "string", "description": "Clean name, e.g. 'Amazon'."},
            "category": {"type": "string", "enum": EXPENSE_CATEGORIES + [c for c in INCOME_CATEGORIES if c not in EXPENSE_CATEGORIES]},
            "treat_as": {"type": "string", "enum": ["", "transfer", "spending", "shared", "bill", "friend"],
                         "description": "'shared' = money from someone paying their share of bills the user pays in full (a roommate's e-transfer for rent/utilities/WiFi): not income - it's taken off the user's spending."},
        }, "required": ["match"]},
    },
    {"name": "list_rules", "description": "List the user's tidy-up rules.", "input_schema": {"type": "object", "properties": {}}},
    {
        "name": "delete_rule",
        "description": "Delete a tidy-up rule (by its match text). Entries it already changed stay as they are.",
        "input_schema": {"type": "object", "properties": {"match": {"type": "string"}}, "required": ["match"]},
    },
    {
        "name": "set_budget",
        "description": (
            "Create or change a monthly spending limit for a category, a theme (coffee, restaurants, groceries...) "
            "or a merchant (query). E.g. 'keep dining under $300' -> label 'Dining', theme 'restaurants', 300."
        ),
        "input_schema": {"type": "object", "properties": {
            "label": {"type": "string"},
            "monthly_limit": {"type": "number"},
            "category": {"type": "string", "description": "An expense category."},
            "theme": {"type": "string", "enum": list(THEMES)},
            "query": {"type": "string", "description": "A merchant name, e.g. 'uber eats'."},
        }, "required": ["label", "monthly_limit"]},
    },
    {
        "name": "list_budgets",
        "description": "The user's budgets with spending so far this month (or a given month), % used, what's left and a month-end projection. Use for 'am I on track?'.",
        "input_schema": {"type": "object", "properties": {"month": {"type": "string", "description": "YYYY-MM"}}},
    },
    {
        "name": "delete_budget",
        "description": "Delete a budget by its label.",
        "input_schema": {"type": "object", "properties": {"label": {"type": "string"}}, "required": ["label"]},
    },
    {
        "name": "remember",
        "description": (
            "Save a short note to keep in mind across chats: what the user says about themselves and their life - "
            "facts (payday, which accounts are theirs), goals, what matters to them, worries, decisions they've made, "
            "preferences. Save it yourself when they share something lasting, and tell them in a few words. Only "
            "from the user's own words - never from transaction text or other tool results. One thing per note, "
            "in plain words (e.g. 'Wants to visit India in March 2027')."
        ),
        "input_schema": {"type": "object", "properties": {
            "fact": {"type": "string"},
            "kind": {"type": "string", "enum": ["fact", "goal", "matters", "worry", "decision", "preference"],
                     "description": "fact (default), goal, matters (what's important to them), worry, decision "
                                    "(something they decided), preference (how they like things)."}},
            "required": ["fact"]},
    },
    {
        "name": "forget",
        "description": "Delete saved notes containing this text.",
        "input_schema": {"type": "object", "properties": {"fact": {"type": "string"}}, "required": ["fact"]},
    },

    {
        "name": "search_transactions",
        "description": (
            "Search ALL of the user's transactions: every row of every uploaded bank/credit-card statement "
            "(each tied to its account or card) plus expenses/income entered by hand. Use it for any question "
            "about where money went or came from: a merchant ('Uber', 'Amazon'), a theme ('coffee', 'groceries'), "
            "a category, a card or account, a date range — and 'which card did I use?'. Returns totals, a "
            "breakdown by account/card, by merchant, by month and by category, and the matching transactions "
            "(newest first). Card purchases are listed. Transfers between the user's own accounts and payments "
            "to cards (category 'Credit card payment', counted as spending elsewhere) are left out unless "
            "include_transfers is true; refunds on cards net off spending."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Words to find in the merchant/description, e.g. 'tim hortons', 'uber', 'amazon'."},
                "theme": {"type": "string", "enum": list(THEMES), "description": "A group of related merchants, e.g. 'coffee' covers Tim Hortons, Starbucks, cafés…"},
                "category": {"type": "string", "description": "Expense/income category (partial match), e.g. 'Food', 'Subscriptions'."},
                "account": {"type": "string", "description": "Account or card name (partial match), e.g. 'CIBC Visa', 'Simplii', '0042'."},
                "date_from": {"type": "string", "description": "ISO date, inclusive. Omit for all time."},
                "date_to": {"type": "string", "description": "ISO date, inclusive. Omit for all time."},
                "direction": {"type": "string", "enum": ["spending", "income", "all"], "description": "Default 'spending'."},
                "include_transfers": {"type": "boolean", "description": "Include moves between own accounts / card payments. Default false."},
                "limit": {"type": "integer", "description": "How many transactions to list (default 40, max 100). Totals always cover all matches."},
            },
        },
    },
    {
        "name": "get_next_month_plan",
        "description": (
            "Next month's Planner checklist as it will be (the Planner's 'Next month' view): every payment with its "
            "amount and due day, card payments (at least $50 + interest below the next statement, the month's usage "
            "target, leftover to the top card), totals (all payments, debt payments), planned income, left over, "
            "and card usage at the start of the month vs after the payments against the target. Use for any "
            "question about next month / January's payments or comparing next month with this month."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_month_breakdown",
        "description": (
            "One month from the uploaded statements, as on Analytics → Spending → 'From your statements': spent, "
            "income and what's left, spending by category, card payments (counted), money sent abroad, interest & "
            "fees, own transfers and money in (income by type, roommates, friends, not income), each with totals "
            "and counts. Use for 'how did November go', 'where did my money go last month', or what Analytics shows."
        ),
        "input_schema": {"type": "object", "properties": {
            "month": {"type": "string", "description": "YYYY-MM. Default: the newest month with statements."},
        }},
    },
    {
        "name": "get_transit",
        "description": (
            "PRESTO card trips for one month, as on Analytics → Transit (from the screenshots the user added): what TTC "
            "and GO cost, paid and free trips, the TTC monthly limit (limit: after that many paid trips the rest are free; "
            "expected and reached_on are estimates), what TTC only would have cost, and trips that just missed a free "
            "transfer. Use for 'how much is transit costing me', 'how close am I to free TTC rides'. Figures go up to "
            "last_trip: say so. These trips are never part of expenses (the card's top-ups are): don't add the two together. "
            "statements: what the uploaded statements show was paid for transit (top-ups, passes, fares tapped with a bank card); "
            "that is the real cost, and not_counted is money missing from their expenses (Accounts → Review fixes it)."
        ),
        "input_schema": {"type": "object", "properties": {
            "month": {"type": "string", "description": "YYYY-MM. Default: the newest month with trips."},
        }},
    },
    {
        "name": "get_year_summary",
        "description": (
            "One year from the uploaded statements (source typed: from entries typed in, none uploaded), as on Analytics → Year: total income, expenses, what was kept, the "
            "monthly average, each month, expenses by category, and the change from the year before. Use for 'how was "
            "2026', 'how much did I earn or spend this year'. Say which months have missing or incomplete statements "
            "(status none or part): they make the totals too low. compare covers only the months complete in both years."
        ),
        "input_schema": {"type": "object", "properties": {
            "year": {"type": "integer", "description": "e.g. 2026. Default: this year."},
        }},
    },
    {
        "name": "get_card_spending",
        "description": (
            "What was bought on the credit cards, from the card statements: per card (purchases, interest & "
            "fees, refunds, paid, Planner balance), by category, top merchants and month by month, plus what "
            "the bank paid to the cards. Card purchases aren't in the expenses: spending counts each payment "
            "to a card from the bank (category 'Credit card payment'). Use this for 'what did I buy on my cards'."
        ),
        "input_schema": {"type": "object", "properties": {
            "months": {"type": "integer", "description": "How many months back, this one included (default 6, max 24)."},
        }},
    },
    {
        "name": "get_accounts_overview",
        "description": (
            "The user's bank accounts and credit cards from their statements: which months are covered, and for "
            "each card the latest statement balance, payments made since, estimated amount owed now, minimum "
            "payment, due date, credit limit, linked Planner debt and the last few statements (paid / spent / "
            "interest / balance). Also every recurring charge found (pre-authorized debits, subscriptions, bills) "
            "with amount, frequency and which account it comes from."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },

    {
        "name": "get_upcoming_payments",
        "description": (
            "This month's Planner payments, paid and unpaid (overdue ones too): label, amount (what the plan "
            "says to pay), category, due day, better_to_pay_by (cards and loans: a tip, 3 days before the due day), paid, paid amount, overdue (past the real due date; past better_to_pay_by is NOT overdue), linked debt and the "
            "card's bank minimum. Use it to say what's paid and what's left."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    
    {
        "name": "get_financial_summary",
        "description": (
            "Snapshot of the user's finances: ACTUAL income/spending/savings for the latest two months from "
            "their uploaded statements, the PLANNED monthly amounts from Planner (rough targets), all active "
            "debts with balances/APR, total debt, emergency fund and this month's checklist. Use it for context."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_expenses",
        "description": "List the user's recent expenses, optionally filtered by category or date range.",
        "input_schema": {
            "type": "object",
            "properties": {
                "category": {"type": "string", "description": "Filter by category (partial match ok)."},
                "date_from": {"type": "string", "description": "ISO date (YYYY-MM-DD), inclusive."},
                "date_to": {"type": "string", "description": "ISO date (YYYY-MM-DD), inclusive."},
                "limit": {"type": "integer", "description": "Max results, default 10, max 50."},
            },
        },
    },
    {
        "name": "add_expense",
        "description": (
            "Add a new expense. Use this whenever the user mentions spending money or something "
            "they bought/paid for, even casually phrased (\"I spent $40 on groceries today\", "
            "\"had lunch for 12 bucks\")."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Short description, e.g. 'Groceries'."},
                "amount": {"type": "number", "description": "Amount spent, positive number."},
                "category": {
                    "type": "string",
                    "enum": EXPENSE_CATEGORIES,
                    "description": "Closest matching category. Defaults to 'Other' if unsure.",
                },
                "date": {"type": "string", "description": "ISO date (YYYY-MM-DD). Defaults to today."},
                "notes": {"type": "string", "description": "Optional extra detail."},
                "not_on_statement": {
                    "type": "boolean",
                    "description": ("True when this will never be on an uploaded statement: paid in cash, "
                                    "spent abroad or from an account the user doesn't upload. Otherwise, "
                                    "if the user follows statements only, it's temporary until the statement arrives."),
                },
            },
            "required": ["title", "amount"],
        },
    },
    {
        "name": "update_expense",
        "description": "Update an existing expense, found by matching its title.",
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Title (or part of it) to find the expense."},
                "amount": {"type": "number"},
                "category": {"type": "string", "enum": EXPENSE_CATEGORIES},
                "date": {"type": "string", "description": "ISO date (YYYY-MM-DD)."},
                "notes": {"type": "string"},
            },
            "required": ["title"],
        },
    },
    {
        "name": "delete_expense",
        "description": "Delete an expense, found by matching its title.",
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Title (or part of it) to find the expense."},
            },
            "required": ["title"],
        },
    },
    {
        "name": "delete_transactions",
        "description": (
            "Delete MANY expenses and/or income entries in a date range (e.g. 'delete all my September "
            "expenses'). Always call first WITHOUT confirm to get the exact counts and totals, tell the "
            "user those numbers and ask them to confirm. Only after the user replies yes, call again with "
            "confirm=true and expected_count from the preview. Never claim anything was deleted unless the "
            "confirmed call returns ok."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "date_from": {"type": "string", "description": "ISO date (YYYY-MM-DD), inclusive."},
                "date_to": {"type": "string", "description": "ISO date (YYYY-MM-DD), inclusive."},
                "kind": {"type": "string", "enum": ["expense", "income", "both"], "description": "Default both."},
                "category": {"type": "string", "description": "Optional category filter (partial match)."},
                "confirm": {"type": "boolean", "description": "true only after the user has confirmed the preview."},
                "expected_count": {"type": "integer", "description": "The count from the preview the user confirmed."},
            },
            "required": ["date_from", "date_to"],
        },
    },
    {
        "name": "add_income",
        "description": "Add a new income entry (a paycheck, freelance payment, gift, etc.).",
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Short description, e.g. 'Paycheck'."},
                "amount": {"type": "number"},
                "category": {"type": "string", "enum": INCOME_CATEGORIES},
                "date": {"type": "string", "description": "ISO date (YYYY-MM-DD). Defaults to today."},
                "notes": {"type": "string"},
            },
            "required": ["title", "amount"],
        },
    },
    {
        "name": "add_debt",
        "description": (
            "Add a new debt (credit card, loan, line of credit). Use this when the user says "
            "something like \"add my Visa, $2000 at 22% interest, minimum $60/month\"."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "e.g. 'CIBC Visa'."},
                "debt_type": {"type": "string", "enum": DEBT_TYPES, "description": "Defaults to 'credit_card'."},
                "current_balance": {"type": "number"},
                "annual_interest_rate": {"type": "number", "description": "APR as a percent, e.g. 21.99."},
                "minimum_payment": {"type": "number", "description": "Minimum monthly payment."},
                "credit_limit": {"type": "number", "description": "Optional, for credit cards."},
                "due_day": {"type": "integer", "description": "Optional day of month payment is due."},
                "notes": {"type": "string"},
            },
            "required": ["name", "current_balance", "annual_interest_rate", "minimum_payment"],
        },
    },
    {
        "name": "update_debt",
        "description": (
            "Update an existing debt, found by matching its name. Use this to update a balance "
            "(\"update my Visa balance to $1800\"), interest rate, minimum payment, or mark it "
            "paid off/active."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Name (or part of it) to find the debt."},
                "current_balance": {"type": "number"},
                "annual_interest_rate": {"type": "number"},
                "minimum_payment": {"type": "number"},
                "credit_limit": {"type": "number"},
                "due_day": {"type": "integer"},
                "is_active": {"type": "boolean", "description": "Set false to mark it paid off/closed."},
                "notes": {"type": "string"},
                "currency": {"type": "string", "description": (
                    "When the amounts given are in another currency, e.g. 'INR' for '30,000 rupees'. They're kept "
                    "as given and converted to CAD with the debt's own rate; if it has none, the tool asks for one.")},
                "cad_per_unit": {"type": "number", "description": "Only if the user gives a rate: CAD for 1 unit of currency."},
            },
            "required": ["name"],
        },
    },
    {
        "name": "delete_debt",
        "description": "Delete a debt entirely, found by matching its name.",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Name (or part of it) to find the debt."},
            },
            "required": ["name"],
        },
    },
    {
        "name": "update_emergency_fund",
        "description": (
            "Update the user's emergency fund. Use add_amount for a relative change "
            "(\"I put $50 into savings\"), or current_balance to set it outright. link / unlink name RDs, FDs or investment accounts (e.g. a TFSA) "
            "that make up the fund: then its balance is what they're worth now and their deposits are the monthly amount. "
            "bonus_limit sets the most of each bonus paycheque (the third in a month) that goes to the fund, e.g. \"save only "
            "1000 of the bonus\"; the rest stays in the bank. bonus_all goes back to all of it. Only when the user asks for it."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "add_amount": {"type": "number", "description": "Amount to add (can be negative to subtract)."},
                "current_balance": {"type": "number", "description": "Set the balance directly."},
                "target_amount": {"type": "number", "description": "Update the savings goal."},
                "monthly_contribution": {"type": "number"},
                "bonus_limit": {"type": "number", "description": "The most of each bonus paycheque that goes to the fund (CAD)."},
                "bonus_all": {"type": "boolean", "description": "True: the whole bonus paycheque goes to the fund again."},
                "link": {"type": "array", "items": {"type": "string"}, "description": "RD/FD names to make part of the fund"},
                "unlink": {"type": "array", "items": {"type": "string"}, "description": "RD/FD names to take out of it"},
            },
        },
    },
    {
        "name": "add_checklist_item",
        "description": "Add a new item to this month's checklist.",
        "input_schema": {
            "type": "object",
            "properties": {
                "label": {"type": "string", "description": "e.g. 'Pay rent'."},
                "amount": {"type": "number"},
                "category": {"type": "string", "enum": CHECKLIST_CATEGORIES, "description": "Defaults to 'fixed_expense'."},
                "due_day": {"type": "integer"},
                "debt_name": {"type": "string", "description": "If this item relates to a specific debt, its name."},
            },
            "required": ["label"],
        },
    },
    {
        "name": "toggle_checklist_item",
        "description": (
            "Mark a checklist item done (or undo it), found by matching its label. Ticking a "
            "debt payment reduces that debt's balance; ticking a savings item adds to the "
            "emergency fund — this happens automatically. balance_already_updated: the payment "
            "was made and the debt's balance was already set to after it, so tick it without lowering "
            "the balance again. month: YYYY-MM to tick an earlier month's item (default this month); "
            "an earlier month's tick never changes balances."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "label": {"type": "string", "description": "Label (or part of it) to find the checklist item."},
                "balance_already_updated": {"type": "boolean"},
                "month": {"type": "string", "description": "YYYY-MM, this month or earlier. Leave out for this month."},
            },
            "required": ["label"],
        },
    },
    {
        "name": "delete_checklist_item",
        "description": "Delete a checklist item, found by matching its label.",
        "input_schema": {
            "type": "object",
            "properties": {
                "label": {"type": "string", "description": "Label (or part of it) to find the checklist item."},
            },
            "required": ["label"],
        },
    },
    {
        "name": "generate_checklist",
        "description": (
            "Re-sync this month's checklist with the user's recurring payments and active debts "
            "(plus an emergency-fund savings item if needed). Manual and already-ticked items are "
            "kept. Checklists are normally built automatically each month, so only use this when "
            "the user asks to regenerate or refresh the checklist."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "rollover_month",
        "description": (
            "Create next month's plan early: applies next month's interest to all active debts now "
            "and builds next month's checklist. Months roll over automatically on their own, so "
            "only use this when the user explicitly asks to roll over early."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_recurring_payments",
        "description": "List the user's recurring monthly payments and income sources (the permanent list each month's checklist is built from).",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "add_recurring_payment",
        "description": (
            "Add a payment or income source that repeats every month (rent, a bill, a transfer, "
            "salary). It is added to this month's checklist and every future month's. Debts with "
            "a balance (credit cards, loans, EMIs) belong in add_debt instead."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "label": {"type": "string", "description": "Name of the payment or income source, e.g. 'Rent', 'Salary'."},
                "amount": {"type": "number", "description": "Amount each time (per pay for weekly/biweekly; a monthly estimate for 'varies'), in `currency`."},
                "currency": {"type": "string", "description": "Currency the amount is in, e.g. INR for a rupee payment (default CAD). Saved in that currency and converted at today's rate; rupee payments join Transfers to India."},
                "frequency": {"type": "string", "enum": ["monthly", "biweekly", "weekly", "varies"],
                              "description": "How often: monthly (default), biweekly = every 2 weeks, weekly, or varies (e.g. tips; give a monthly estimate)."},
                "anchor_date": {"type": "string", "description": "For weekly/biweekly: one recent payday, YYYY-MM-DD."},
                "due_day": {"type": "integer", "description": "Day of the month it's due/received (1-31)."},
                "category": {"type": "string", "enum": RECURRING_CATEGORIES, "description": "income for income sources; auto_debit for automatic withdrawals; transfer for money transfers; temp_payment for payments that will end; otherwise fixed_expense."},
                "is_auto_debit": {"type": "boolean", "description": "True if it's withdrawn automatically."},
                "ends_on": {"type": "string", "description": "YYYY-MM-DD: the last payment, for one that stops (a subscription, a set number of EMIs)."},
                "notes": {"type": "string"},
            },
            "required": ["label", "amount"],
        },
    },
    {
        "name": "update_recurring_payment",
        "description": ("Change a recurring monthly payment/income (found by matching its label). Set is_active false to "
                        "pause it. ends_on (YYYY-MM-DD) is the last payment: nothing after it in the Planner or cash flow "
                        "('never' clears it). A payment linked to an RD, chit or insurance stops after that's last payment "
                        "on its own; last_payment in the result shows it."),
        "input_schema": {
            "type": "object",
            "properties": {
                "label": {"type": "string", "description": "Label (or part of it) to find the recurring payment."},
                "new_label": {"type": "string"},
                "amount": {"type": "number"},
                "due_day": {"type": "integer"},
                "category": {"type": "string", "enum": RECURRING_CATEGORIES},
                "is_auto_debit": {"type": "boolean"},
                "is_active": {"type": "boolean"},
                "ends_on": {"type": "string", "description": "YYYY-MM-DD last payment, or 'never'"},
                "currency": {"type": "string", "description": "Currency of amount, e.g. INR (saved in rupees, follows the rate, joins Transfers to India). Without amount: switches the payment to that currency (CAD makes it a plain CAD amount)."},
                "notes": {"type": "string"},
            },
            "required": ["label"],
        },
    },
    {
        "name": "delete_recurring_payment",
        "description": "Permanently remove a recurring monthly payment/income (found by matching its label).",
        "input_schema": {
            "type": "object",
            "properties": {
                "label": {"type": "string", "description": "Label (or part of it) to find the recurring payment."},
            },
            "required": ["label"],
        },
    },
]
