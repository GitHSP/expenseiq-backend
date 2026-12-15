"""
What you can afford to invest: the money that's safely free each month after the
Planner's own plan (pay, bills, savings and the debt payments it plans next month),
checked against what the statements show you really spend. The lower of the two is
the safe figure.

Also the things to weigh first, as general information (not advice): the emergency
fund against its target, and each debt's interest rate. Paying a debt off "earns" its
rate for certain; a diversified stock fund's return isn't guaranteed.
"""
from decimal import Decimal

from django.utils import timezone

D0 = Decimal("0.00")
# Long-run yearly return often quoted for broad, diversified stock index funds. Shown as
# context only: past returns, before fees, never a promise, with big drops on the way.
MARKET_LOW, MARKET_HIGH = 5, 8
HIGH_RATE = Decimal("8")           # a debt above this costs more than markets have typically returned


def _money(v):
    return str(Decimal(v).quantize(Decimal("0.01")))


def build_invest_room(user, today=None):
    from .investments import emergency_fund
    from .models import Debt
    from .outlook import _averages
    from .services import preview_next_month

    today = today or timezone.localdate()
    nxt = preview_next_month(user, today)
    # Only the paycheques that come every month: a third biweekly one is a bonus.
    bonus_pay = Decimal(nxt.get("extra_paycheques") or 0)
    income = Decimal(nxt["income_total"]) - bonus_pay
    debt_rows = [r for r in nxt["payments"] if r["category"] in ("debt_min", "debt_extra")]
    debts_pay = sum((Decimal(r["amount"]) for r in debt_rows), D0)
    other_rows = [r for r in nxt["payments"] if r["category"] not in ("debt_min", "debt_extra")]
    savings = sum((Decimal(r["amount"]) for r in other_rows if r["category"] == "savings"), D0)
    bills = sum((Decimal(r["amount"]) for r in other_rows if r["category"] != "savings"), D0)
    # The Planner's planned extra on debts (avalanche: everything left over goes to the top debt).
    extra = Decimal(nxt["extra"] or 0)
    by_plan_left = income - bills - savings - debts_pay - extra

    avg = _averages(user, today)
    by_statements = None
    if avg["source"] == "statements":
        living = Decimal(str(round(avg["living"], 2)))
        # Statement spending already has what was bought on the cards (the card payments pay
        # for it) and the savings transfers, so only the loans' payments come off on top.
        # Paying the cards down beyond new spending would come on top of this.
        loans = sum((d.minimum_payment for d in Debt.objects.filter(user=user, is_active=True, current_balance__gt=0)
                     .exclude(debt_type="credit_card")), D0)
        left = income - living - loans
        by_statements = {"months": avg["months"], "spending": _money(living), "loan_payments": _money(loans),
                         "left": _money(left)}

    lefts = [by_plan_left] + ([Decimal(by_statements["left"])] if by_statements else [])
    safe = max(min(lefts), D0)

    fund, _ = emergency_fund(user, today)
    fund_row = None
    if fund is not None:
        target = fund.target_amount or D0
        fund_row = {"balance": _money(fund.current_balance), "target": _money(target),
                    "percent": float(round(fund.current_balance / target * 100, 1)) if target else None,
                    "monthly": _money(fund.monthly_contribution), "funded": bool(fund.is_funded)}

    debts = [{"name": d.name, "rate": str(d.annual_interest_rate), "balance": _money(d.current_balance),
              "high": d.annual_interest_rate > HIGH_RATE}
             for d in Debt.objects.filter(user=user, is_active=True, current_balance__gt=0).order_by("-annual_interest_rate")]
    high = [d for d in debts if d["high"]]

    first = []
    if fund_row and not fund_row["funded"]:
        first.append("fund")
    if high:
        first.append("debts")

    return {
        "as_of": today.isoformat(),
        "month": f"{nxt['year']}-{nxt['month']:02d}",
        "income": _money(income),
        "bonus_paycheque": _money(bonus_pay) if bonus_pay else None,
        "by_plan": {"bills": _money(bills), "savings": _money(savings), "debt_payments": _money(debts_pay),
                    "debt_extra": _money(extra), "left": _money(by_plan_left)},
        "by_statements": by_statements,
        "safe_monthly": _money(safe),
        "emergency_fund": fund_row,
        "debts": debts,
        "high_rate_debt": _money(sum((Decimal(d["balance"]) for d in high), D0)),
        "weigh_first": first,
        "market_range": [MARKET_LOW, MARKET_HIGH],
        "note": ("General information, not investment advice. Paying off a debt saves its interest rate for "
                 f"certain; broad stock index funds have returned roughly {MARKET_LOW}-{MARKET_HIGH}% a year over "
                 "long periods in the past, with large drops along the way and no guarantee."),
    }
