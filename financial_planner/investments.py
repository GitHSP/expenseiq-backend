"""
Figures for an investment: what's been paid, what it's worth now, and what
it comes to at the end. All amounts are in the investment's own currency.

  insurance - premiums grow at the expected return, less the yearly cost
              (insurance, fee, tax) taken monthly; when the user enters the
              cash value from a statement, the projection starts from it.
              Its worth is the cash value less any surrender charge.
  rd        - each deposit (monthly, every 2 weeks or weekly) compounds until
              maturity: sum of P * (1 + r/q) ** (q * years_held). It may have no
              end date (e.g. Wealthsimple), and a balance from the statement or
              app replaces the estimate up to its date.
  fd        - one deposit compounding until maturity, or (interest paid out)
              the deposit stays the same and the interest comes in each period.
  chit      - instalments differ every month, so they're logged; what's left
              is estimated from the recent ones. A prized chit's money may sit
              in a deposit earning simple interest.
"""
from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

CENT = Decimal("0.01")
PER_YEAR = {"monthly": 12, "quarterly": 4, "half_yearly": 2, "yearly": 1}
COMPOUND = {"quarterly": 4, "monthly": 12, "yearly": 1}
STEP_DAYS = {"weekly": 7, "biweekly": 14}


def _money(v):
    return None if v is None else Decimal(v).quantize(CENT, rounding=ROUND_HALF_UP)


def months_between(a, b):
    """Whole months from a to b (0 when b is before a)."""
    if b < a:
        return 0
    return (b.year - a.year) * 12 + b.month - a.month - (1 if b.day < a.day else 0)


def add_months(d, n):
    y, m = divmod(d.month - 1 + n, 12)
    y, m = d.year + y, m + 1
    return date(y, m, min(d.day, monthrange(y, m)[1]))


# How an investment's payments repeat in the Planner.
PLANNER_FREQUENCY = {"monthly": "monthly", "weekly": "weekly", "biweekly": "biweekly",
                     "quarterly": "quarterly", "half_yearly": "halfyear", "yearly": "yearly"}


def sync_planner_payment(inv, create=False):
    """Keep the Planner payment that pays this investment in step with it:
    created (create=True) for an RD, chit or insurance with a payment; amount,
    currency, how often and the day follow the investment; stopped when the
    investment is closed. FDs are paid once, so they get none. Returns the item."""
    from .fx import current_rates
    from .models import RecurringItem
    rec = inv.recurring_item
    if not inv.is_active:
        if rec is not None and rec.is_active:
            rec.is_active = False
            rec.save(update_fields=["is_active", "updated_at"])
        return rec
    pay = Decimal(inv.payment or 0)
    if inv.kind == "fd" or pay <= 0 or (rec is None and not create):
        return rec
    if inv.currency == "CAD":
        cad, original, code = pay, None, ""
    else:
        rate = current_rates(inv.user).get(inv.currency)
        if not rate:
            return rec                       # no rate yet: can't put a CAD amount on it
        cad, original, code = _money(pay / Decimal(str(rate))), pay, inv.currency
    freq = PLANNER_FREQUENCY.get(inv.payment_frequency, "monthly")
    fields = dict(amount=_money(cad), original_amount=original, original_currency=code, frequency=freq,
                  anchor_date=inv.start_date if freq != "monthly" else None,
                  due_day=inv.start_date.day if freq not in ("weekly", "biweekly") else None)
    if rec is None:
        rec = RecurringItem.objects.create(
            user=inv.user, label=inv.name, is_auto_debit=False,
            category="fixed_expense" if inv.kind == "insurance" else "transfer", **fields)
        inv.recurring_item = rec
        inv.save(update_fields=["recurring_item", "updated_at"])
    else:
        changed = [k for k, v in fields.items() if getattr(rec, k) != v]
        if changed:
            for k in changed:
                setattr(rec, k, fields[k])
            rec._originals_given = True
            rec.save()
    return rec


def last_payment_date(inv):
    """When the last premium, instalment or deposit is due, or None (no end known)."""
    n = inv.months or 0
    if inv.kind == "rd" and n:
        step = STEP_DAYS.get(inv.payment_frequency)
        if not step:
            return add_months(inv.start_date, n - 1)
        maturity = add_months(inv.start_date, n)
        k = max(((maturity - inv.start_date).days - 1) // step, 0)
        return inv.start_date + timedelta(days=step * k)
    if inv.kind == "chit" and n:
        return add_months(inv.start_date, n - 1)
    if inv.kind == "insurance" and inv.paying_years:
        months_per = 12 // PER_YEAR.get(inv.payment_frequency, 12)
        return add_months(inv.start_date, inv.paying_years * 12 - months_per)
    return None


def summarize(inv, today=None):
    today = today or date.today()
    fn = {"insurance": _insurance, "rd": _rd, "chit": _chit, "fd": _fd, "portfolio": _portfolio}[inv.kind]
    out = fn(inv, today)
    return {k: (str(_money(v)) if isinstance(v, Decimal) else v) for k, v in out.items()}


# ── insurance ──

def _insurance(inv, today):
    step = 12 // PER_YEAR.get(inv.payment_frequency, 12)
    pay = Decimal(inv.payment)
    total_periods = inv.paying_years * 12 // step if inv.paying_years else None
    started = today >= inv.start_date
    elapsed = months_between(inv.start_date, today)
    paid = min(elapsed // step + 1, total_periods or 10 ** 6) if started else 0
    g = (1 + Decimal(inv.rate) / 100) ** (Decimal(1) / 12)
    monthly_cost = Decimal(inv.yearly_cost or 0) / 12

    def premium_month(m):
        return m % step == 0 and (total_periods is None or m // step < total_periods)

    def grow(value, from_month, to_month, g=g):
        # value at from_month (that month's premium and deduction done) -> to_month.
        # Each month, as the insurer does it: the premium comes in, the month's
        # cost comes out, and what's left earns that month's growth.
        for m in range(from_month + 1, to_month + 1):
            if premium_month(m):
                value += pay
            value = max(value - monthly_cost, Decimal(0)) * g
        return value

    if inv.current_value is not None:
        base_month = months_between(inv.start_date, inv.current_value_date or today)
        base, basis = Decimal(inv.current_value), "statement"
    else:
        base_month, base, basis = 0, pay, "estimate"
    value_now = grow(base, base_month, elapsed) if started else Decimal(0)

    maturity_date = add_months(inv.start_date, inv.term_years * 12) if inv.term_years else None
    projected = grow(base, base_month, inv.term_years * 12) if inv.term_years else None
    months_left = months_between(today, maturity_date) if maturity_date else None
    charge = Decimal(inv.surrender_charge) if inv.surrender_charge is not None else None
    surrender_value = max(value_now - charge, Decimal(0)) if charge is not None else value_now

    # Expected value: the fund at a few points ahead, at the expected return
    # and 2% either side (index-linked returns aren't guaranteed).
    rate = Decimal(inv.rate)
    rates = sorted({max(rate - 2, Decimal(0)), rate, rate + 2})
    points = [elapsed + 12, elapsed + 60, elapsed + 120]
    if inv.term_years and inv.term_years * 12 > points[-1]:
        points.append(inv.term_years * 12)
    expected = []
    if started:
        for at in points:
            row = {"date": add_months(inv.start_date, at).isoformat(),
                   "paid": str(_money(pay * min(at // step + 1, total_periods or 10 ** 6))), "values": []}
            for r in rates:
                gr = (1 + r / 100) ** (Decimal(1) / 12)
                row["values"].append(str(_money(grow(base, base_month, at, g=gr))))
            expected.append(row)
    per_month = pay / step
    split = ({"premium": str(_money(per_month)), "cost": str(_money(monthly_cost)),
              "invested": str(_money(max(per_month - monthly_cost, Decimal(0))))}
             if inv.yearly_cost else None)
    return {
        "paid_so_far": pay * paid,
        "payments_made": paid,
        "payments_left": max(total_periods - paid, 0) if total_periods is not None else None,
        "still_to_pay": pay * max(total_periods - paid, 0) if total_periods is not None else None,
        "premiums_end": add_months(inv.start_date, inv.paying_years * 12).isoformat() if inv.paying_years else None,
        "maturity_date": maturity_date.isoformat() if maturity_date else None,
        "months_left": months_left,
        "value_now": value_now,
        "value_basis": basis,                          # "statement" or "estimate"
        "projected_maturity": projected,
        "quoted_maturity": inv.maturity_value,
        "total_premiums": pay * total_periods if total_periods is not None else None,
        "surrender_charge": charge,
        "surrender_value": surrender_value,           # what cancelling now would pay
        "yearly_cost": inv.yearly_cost,
        "expected_rates": [str(r.normalize()) for r in rates],
        "expected": expected,
        "monthly_split": split,
        "worth": surrender_value,
    }


# ── recurring deposit ──

def _rd(inv, today):
    n = inv.months or 0
    pay = Decimal(inv.payment)
    q = COMPOUND.get(inv.compounding, 4)
    r = Decimal(inv.rate) / 100
    step = STEP_DAYS.get(inv.payment_frequency)        # None = monthly
    maturity_date = add_months(inv.start_date, n) if n else None

    def deposit_on(i):
        return inv.start_date + timedelta(days=step * i) if step else add_months(inv.start_date, i)

    def deposits_until(limit):
        # Deposits made up to the limit date, and never on or after maturity.
        out, i = [], 0
        while True:
            d = deposit_on(i)
            if d > limit or (maturity_date and d >= maturity_date):
                return out
            out.append(d)
            i += 1

    def years(a, b):
        return Decimal(months_between(a, b)) / 12 if not step else Decimal(max((b - a).days, 0)) / 365

    def grown(amount, a, b):
        return amount * (1 + r / q) ** (q * years(a, b))

    # A balance from the statement or app replaces the estimate up to its date.
    base = Decimal(inv.current_value) if inv.current_value is not None else None
    base_date = (inv.current_value_date or today) if base is not None else None

    def value_at(at):
        ds = deposits_until(at)
        if base is None:
            return sum((grown(pay, d, at) for d in ds), Decimal(0))
        later = sum((grown(pay, d, at) for d in ds if d > base_date), Decimal(0))
        return base * (1 + r / q) ** (q * Decimal(max((at - base_date).days, 0)) / 365) + later

    made = len(deposits_until(today))
    value_now = value_at(today)
    out = {
        "paid_so_far": pay * made,
        "payments_made": made,
        "value_now": value_now,
        "value_basis": "statement" if base is not None else "estimate",
    }
    if not maturity_date:                               # no end date, e.g. Wealthsimple
        return {**out, "payments_left": None, "still_to_pay": None, "maturity_date": None,
                "months_left": None, "calculated_maturity": None, "maturity": None,
                "interest": value_now - pay * made, "matured": False, "worth": value_now}

    total = len(deposits_until(maturity_date))
    calculated = value_at(maturity_date)
    maturity = Decimal(inv.maturity_value) if inv.maturity_value is not None else calculated
    matured = today >= maturity_date
    if matured:
        value_now = maturity
    return {
        **out,
        "payments_total": total,
        "payments_left": total - made,
        "still_to_pay": pay * (total - made),
        "maturity_date": maturity_date.isoformat(),
        "months_left": months_between(today, maturity_date),
        "calculated_maturity": calculated,
        "maturity": maturity,
        "interest": maturity - pay * total,
        "value_now": value_now,
        "matured": matured,
        "worth": value_now,
    }


# ── investment account (e.g. a Wealthsimple TFSA) ──

def _portfolio(inv, today):
    """Regular deposits with no end date, growing at the expected rate, and the balance
    from the app when one is typed in (like an open-ended RD). Registered accounts with
    a contribution room: how much of it the deposits since that date have used."""
    out = _rd(inv, today)
    room = Decimal(inv.contribution_room) if inv.contribution_room is not None else None
    if room is not None and inv.account_type in ("tfsa", "fhsa", "rrsp"):
        since = inv.room_as_of or inv.start_date
        step = STEP_DAYS.get(inv.payment_frequency)
        used, i = Decimal(0), 0
        while True:
            d = inv.start_date + timedelta(days=step * i) if step else add_months(inv.start_date, i)
            if d > today:
                break
            if d > since:
                used += Decimal(inv.payment)
            i += 1
        per_year = Decimal(inv.payment) * (Decimal(365) / step if step else 12)
        left = room - used
        out.update({"room": room, "room_as_of": since.isoformat(), "room_used": used, "room_left": left,
                    "deposits_a_year": per_year,
                    "room_years_left": float(round(left / per_year, 1)) if per_year > 0 and left > 0 else None,
                    "over_room": left < 0})
    return out


# ── fixed deposit ──

def _fd(inv, today):
    n = inv.months or 0
    principal = Decimal(inv.payment)
    r = Decimal(inv.rate) / 100
    maturity_date = add_months(inv.start_date, n)
    years_held = Decimal(max((min(today, maturity_date) - inv.start_date).days, 0)) / 365
    payout = PER_YEAR.get(inv.interest_payout)
    if payout:
        # Interest is paid to the account each period; the deposit itself stays.
        per_period = principal * r / payout
        periods = n * payout // 12
        received = min(months_between(inv.start_date, min(today, maturity_date)) * payout // 12, periods)
        calculated = principal
        interest = per_period * periods
        value_now = principal
        extra = {"interest_per_payout": per_period, "interest_received": per_period * received,
                 "payouts_received": received, "payouts_total": periods}
    else:
        q = COMPOUND.get(inv.compounding, 4)
        calculated = principal * (1 + r / q) ** (Decimal(q * n) / 12)
        value_now = principal * (1 + r / q) ** (q * years_held)
        interest = calculated - principal
        extra = {}
    maturity = Decimal(inv.maturity_value) if inv.maturity_value is not None else calculated
    if not payout and inv.maturity_value is not None:
        interest = maturity - principal
    matured = today >= maturity_date
    if matured:
        value_now = maturity
    return {
        "deposited": principal,
        "maturity_date": maturity_date.isoformat(),
        "months_left": months_between(today, maturity_date),
        "calculated_maturity": calculated,
        "maturity": maturity,
        "interest": interest,
        "interest_so_far": value_now - principal if not payout else extra["interest_received"],
        "value_now": value_now,
        "matured": matured,
        "worth": value_now,
        **extra,
    }


# ── chit ──

def _chit(inv, today):
    payments = list(inv.payments.all())
    paid_total = sum((p.amount for p in payments), Decimal(0))
    count = len(payments)
    n = inv.months or 0
    recent = payments[-3:]
    per_month = (sum((p.amount for p in recent), Decimal(0)) / len(recent)) if recent else Decimal(inv.payment)
    left = max(n - count, 0)
    # An instalment is the chit's set instalment less that month's dividend,
    # and the dividend shrinks as the chit nears its end: the coming
    # instalments rise from today's level to the set instalment by the last,
    # never above it.
    full = Decimal(inv.payment) if inv.payment else (Decimal(inv.chit_value) / n if inv.chit_value and n else None)
    if full is not None and full > per_month and left:
        coming = [per_month + (full - per_month) * k / left for k in range(1, left + 1)]
    else:
        coming = [per_month] * left
    still_to_pay = sum(coming, Decimal(0))
    end_date = add_months(inv.start_date, n - 1) if n else None
    due = min(months_between(inv.start_date, today) + 1, n) if today >= inv.start_date else 0

    deposit = Decimal(inv.deposit_amount) if inv.prized and inv.deposit_where and inv.deposit_amount else None
    interest_now = interest_end = None
    if deposit is not None:
        since = inv.deposit_start or inv.prized_date or today
        rate = Decimal(inv.deposit_rate or 0) / 100

        def interest(until):
            return deposit * rate * Decimal(max((until - since).days, 0)) / 365

        interest_now = interest(today)
        interest_end = interest(max(end_date, today)) if end_date else interest_now

    # Money in and out, to work out the yearly return: instalments paid and to
    # come; the prize when it was paid out, or, kept on deposit, at the end
    # with its interest. A chit not yet prized pays its full value at the end.
    flows = [(p.date, -p.amount) for p in payments]
    flows += [(add_months(inv.start_date, count + k), -amt) for k, amt in enumerate(coming)]
    if inv.prized:
        received = Decimal(inv.prize_amount or 0) + (interest_end or 0)
        worth = (deposit + interest_now if deposit is not None else Decimal(0)) - still_to_pay
        kept = min(deposit, Decimal(inv.prize_amount or 0)) if deposit is not None else Decimal(0)
        if Decimal(inv.prize_amount or 0) > kept:
            flows.append((inv.prized_date or today, Decimal(inv.prize_amount) - kept))
        if end_date and (kept or interest_end):
            flows.append((max(end_date, today), kept + (interest_end or 0)))
    else:
        received = Decimal(inv.chit_value or 0)          # the full value, if taken in the last month
        worth = paid_total
        if end_date and received:
            flows.append((max(end_date, today), received))
    yearly = _xirr(flows)

    # Where the result comes from: the share (dividend) taken off each set
    # instalment, interest on the prize, less the discount bid to take it.
    full_inst = Decimal(inv.payment or 0)
    full_so_far = full_inst * count
    share_so_far = full_so_far - paid_total
    share_at_end = full_inst * n - paid_total - still_to_pay if n else None
    discount = (Decimal(inv.chit_value or 0) - Decimal(inv.prize_amount or 0)) if inv.prized and inv.chit_value else Decimal(0)
    profit_so_far = share_so_far + (interest_now or 0)      # gained so far; the discount counts at the end
    return {
        "set_instalment": full_inst,
        "set_so_far": full_so_far,
        "share_so_far": share_so_far,
        "share_pct_so_far": _pct(share_so_far, full_so_far),
        "share_at_end": share_at_end,
        "bid_discount": discount,
        "profit_so_far": profit_so_far,
        "profit_so_far_pct": _pct(profit_so_far, paid_total),
        "paid_so_far": paid_total,
        "payments_made": count,
        "payments_left": left,
        "months_behind": max(due - count, 0),
        "per_month_estimate": per_month,
        "still_to_pay": still_to_pay,
        "end_date": end_date.isoformat() if end_date else None,
        "months_left": max(n - due, 0),
        "deposit_interest_so_far": interest_now,
        "deposit_interest_at_end": interest_end,
        "deposit_value_now": deposit + interest_now if deposit is not None else None,
        "net_result": received - paid_total - still_to_pay,
        "worth": worth,
        "last_instalment": coming[-1] if coming else None,
        "yearly_return": None if yearly is None else f"{yearly * 100:.1f}",
    }


def _xirr(flows):
    """The yearly rate that makes these dated amounts add up to nothing, or
    None (no money both in and out, or no answer between -99% and 1000%)."""
    if not flows or not any(a > 0 for _, a in flows) or not any(a < 0 for _, a in flows):
        return None
    first = min(d for d, _ in flows)
    pts = [((d - first).days / 365, float(a)) for d, a in flows]

    def npv(r):
        return sum(a / (1 + r) ** t for t, a in pts)

    lo, hi = -0.99, 10.0
    if npv(lo) * npv(hi) > 0:
        return None
    for _ in range(200):
        mid = (lo + hi) / 2
        if npv(lo) * npv(mid) <= 0:
            hi = mid
        else:
            lo = mid
    return (lo + hi) / 2


# ── Planner → Savings ──

def _pct(gain, paid):
    """Gain as a % of everything paid in, one decimal; None if nothing is paid."""
    paid = Decimal(paid or 0)
    if gain is None or paid <= 0:
        return None
    return str((Decimal(gain) / paid * 100).quantize(Decimal("0.1")))


def _insurance_split(inv, s, today):
    """(premium a month, going into the fund a month, cost a month, source)."""
    from .policy_plan import invested_now
    premium = Decimal(inv.payment) * PER_YEAR.get(inv.payment_frequency, 12) / 12
    split = invested_now(inv, today)
    if split is not None:
        return (Decimal(str(split["premium"])), Decimal(str(split["invested"])),
                Decimal(str(split["cost"])) + Decimal(str(split["tax"])), "policy plan")
    if s.get("monthly_split"):
        ms = s["monthly_split"]
        return Decimal(ms["premium"]), Decimal(ms["invested"]), Decimal(ms["cost"]), "yearly statement"
    return premium, premium, None, None


def _monthly_income(user, today):
    """Expected income this month (the Planner's), in CAD."""
    from .models import MonthlyPlan, RecurringItem
    plan = MonthlyPlan.objects.filter(user=user, year=today.year, month=today.month).first()
    if plan and plan.total_income:
        return Decimal(plan.total_income)
    per = {"weekly": Decimal(52) / 12, "biweekly": Decimal(26) / 12, "monthly": 1, "quarterly": Decimal(1) / 3,
           "yearly": Decimal(1) / 12}
    return sum((r.amount * Decimal(per.get(r.frequency, 1)) for r in
                RecurringItem.objects.filter(user=user, category="income", is_active=True)), Decimal(0))


def _to_cad(amount, currency, rates):
    if currency == "CAD":
        return amount
    rate = (rates or {}).get(currency)
    return (amount / Decimal(str(rate))) if rate else None


def emergency_fund(user, today=None):
    """The user's emergency fund, kept in step with the RDs/FDs/savings linked to
    it: balance = what they're worth now (in CAD), monthly contribution = their
    deposits a month. Returns (fund, linked list); linked is [] when none are.
    fund is None when there's no fund and nothing linked."""
    from .models import EmergencyFund, Investment
    fund = EmergencyFund.objects.filter(user=user).first()
    invs = list(Investment.objects.filter(user=user, is_active=True, in_emergency_fund=True).prefetch_related("payments"))
    if not invs:
        return fund, []
    if fund is None:
        fund = EmergencyFund.objects.create(user=user)
    rates = {}
    if any(i.currency != "CAD" for i in invs):
        from .fx import current_rates
        rates = current_rates(user)
    today = today or date.today()
    linked, balance, monthly = [], Decimal("0.00"), Decimal("0.00")
    for inv in invs:
        s = summarize(inv, today)
        worth = _to_cad(Decimal(str(s["value_now"])), inv.currency, rates)
        per_month = Decimal("0.00")
        if inv.kind in ("rd", "portfolio") and not s.get("matured") and s.get("payments_left") != 0:
            step = STEP_DAYS.get(inv.payment_frequency)
            per_month = Decimal(inv.payment) * (Decimal(365) / step / 12 if step else 1)
        per_month = _to_cad(per_month, inv.currency, rates)
        balance += worth or 0
        monthly += per_month or 0
        linked.append({"id": inv.id, "name": inv.name, "kind": inv.kind, "currency": inv.currency,
                       "value_now": s["value_now"], "value_cad": str(_money(worth)) if worth is not None else None,
                       "per_month_cad": str(_money(per_month)) if per_month is not None else None})
    balance, monthly = _money(balance), _money(monthly)
    if (fund.current_balance, fund.monthly_contribution) != (balance, monthly):
        fund.current_balance, fund.monthly_contribution = balance, monthly
        fund.save(update_fields=["current_balance", "monthly_contribution", "updated_at"])
    return fund, linked


def fund_is_linked(user):
    """True when RDs/FDs make up the emergency fund (their deposits already are
    the contribution, so no separate "Emergency savings" transfer is planned)."""
    from .models import Investment
    from .once import once
    return once(("fund linked", user.pk), lambda: Investment.objects.filter(
        user=user, is_active=True, in_emergency_fund=True).exists())


def savings_overview(user, today=None):
    """What goes into savings each month, in each one's own currency: the
    emergency fund, RDs and chits in full, and for insurance only the part of
    the premium that goes into the fund (not the cover's cost). Then the RDs
    and chits in detail (paid in, interest, a prized chit's deposit and
    profit), the insurance policies as long-term goals, and the month's income
    to show the share saved."""
    from .models import EmergencyFund, Investment
    today = today or date.today()
    contributions, savings, long_term = [], [], []
    fund = EmergencyFund.objects.filter(user=user).first()
    if fund and not fund.is_funded and fund.monthly_contribution > 0 and not fund_is_linked(user):
        contributions.append({"name": "Emergency fund", "kind": "emergency", "provider": "", "currency": "CAD",
                              "per_month": str(_money(fund.monthly_contribution)), "payment": str(_money(fund.monthly_contribution)),
                              "frequency": "monthly", "ends": None})
    for inv in Investment.objects.filter(user=user, is_active=True).prefetch_related("payments"):
        s = summarize(inv, today)
        per_month, ends, extra = None, None, {}
        if inv.kind == "insurance":
            ends = s.get("premiums_end")
            if s.get("payments_left") != 0:
                premium, invested, cost, source = _insurance_split(inv, s, today)
                per_month = invested
                extra = {"premium_per_month": str(_money(premium)),
                         "cost_per_month": str(_money(cost)) if cost is not None else None, "split_from": source}
            paid, total = Decimal(s["paid_so_far"]), (Decimal(s["total_premiums"]) if s.get("total_premiums") else None)
            long_term.append({
                "id": inv.id, "name": inv.name, "provider": inv.provider, "currency": inv.currency,
                "value_now": s["value_now"], "value_basis": s["value_basis"], "surrender_value": s["surrender_value"],
                "paid_so_far": s["paid_so_far"], "total_premiums": s.get("total_premiums"),
                "premiums_end": ends, "maturity_date": s.get("maturity_date"), "months_left": s.get("months_left"),
                "projected_maturity": s.get("projected_maturity"), "quoted_maturity": s.get("quoted_maturity"),
                "paid_progress": float(min(paid / total, 1) * 100) if total else None,
                **extra,
            })
        elif inv.kind in ("rd", "portfolio"):
            if not s.get("matured"):
                step = STEP_DAYS.get(inv.payment_frequency)          # every 2 weeks is ~2.17 deposits a month
                per_month = Decimal(inv.payment) * (Decimal(365) / step / 12 if step else 1)
            ends = s.get("maturity_date")
            savings.append({"id": inv.id, "kind": inv.kind, "name": inv.name, "provider": inv.provider, "currency": inv.currency,
                            "paid_so_far": s["paid_so_far"], "payments_made": s["payments_made"],
                            "payments_left": s.get("payments_left"), "value_now": s["value_now"],
                            "interest_so_far": str(_money(Decimal(s["value_now"]) - Decimal(s["paid_so_far"]))),
                            "maturity": s.get("maturity"), "maturity_date": ends,
                            "interest_at_maturity": s.get("interest"), "rate": str(inv.rate),
                            "interest_pct": _pct(s.get("interest"), Decimal(s["maturity"]) - Decimal(s["interest"]))
                            if s.get("maturity") and s.get("interest") else None})
        elif inv.kind == "chit":
            if s.get("payments_left"):
                per_month = Decimal(s["per_month_estimate"])
            ends = s.get("end_date")
            savings.append({"id": inv.id, "kind": "chit", "name": inv.name, "provider": inv.provider, "currency": inv.currency,
                            "paid_so_far": s["paid_so_far"], "payments_made": s["payments_made"],
                            "payments_left": s["payments_left"], "months_behind": s["months_behind"],
                            "still_to_pay": s["still_to_pay"], "per_month": s["per_month_estimate"], "end_date": ends,
                            "chit_value": str(_money(inv.chit_value)) if inv.chit_value is not None else None,
                            "prized": inv.prized, "prized_date": inv.prized_date.isoformat() if inv.prized_date else None,
                            "prize_amount": str(_money(inv.prize_amount)) if inv.prize_amount is not None else None,
                            "deposit_where": inv.get_deposit_where_display() if inv.deposit_where else "",
                            "deposit_rate": str(inv.deposit_rate) if inv.deposit_rate is not None else None,
                            "deposit_value_now": s.get("deposit_value_now"),
                            "deposit_interest_so_far": s.get("deposit_interest_so_far"),
                            "deposit_interest_at_end": s.get("deposit_interest_at_end"),
                            "profit_at_end": s["net_result"], "worth_now": s["worth"],
                            "last_instalment": s["last_instalment"], "yearly_return": s["yearly_return"],
                            **{k: s[k] for k in ("set_instalment", "set_so_far", "share_so_far", "share_pct_so_far",
                                                 "share_at_end", "bid_discount", "profit_so_far", "profit_so_far_pct")},
                            "profit_pct": _pct(s["net_result"], Decimal(s["paid_so_far"]) + Decimal(s["still_to_pay"] or 0))})
        if per_month:
            contributions.append({"name": inv.name, "kind": inv.kind, "provider": inv.provider, "currency": inv.currency,
                                  "per_month": str(_money(per_month)), "payment": str(_money(inv.payment)),
                                  "frequency": inv.payment_frequency, "ends": ends, **extra})
    return {"contributions": contributions, "savings": savings, "long_term": long_term,
            "income_per_month": str(_money(_monthly_income(user, today))),
            "worth": savings_worth(user, today)}


# ── Planner → Savings: what it's all worth, now and ahead ──

WORTH_YEARS = (1, 5, 10, 20)


def _chit_worth_at(inv, s, when, today):
    """A chit's worth on a later date: today's worth moving to what it pays at
    the end (prize and deposit interest, or the full value if not prized),
    reached once every instalment is paid."""
    end = date.fromisoformat(s["end_date"]) if s.get("end_date") else None
    now = Decimal(s["worth"])
    if inv.prized:
        # Deposit and its interest at the end, nothing left to pay.
        final = now + Decimal(s["still_to_pay"] or 0) + (Decimal(s["deposit_interest_at_end"] or 0)
                                                          - Decimal(s["deposit_interest_so_far"] or 0))
    else:
        final = Decimal(inv.chit_value or 0) or now
    if not end or when >= end:
        return final
    total = max((end - today).days, 1)
    return now + (final - now) * Decimal((when - today).days) / total


def _insurance_worth_at(inv, plan, when):
    """From the policy's own plan (middle return): what cancelling would pay
    at the anniversary nearest `when`. None without a plan."""
    if not plan or not plan.get("projections"):
        return None
    proj = plan["projections"][len(plan["projections"]) // 2]
    if not proj["points"]:
        return None
    best = min(proj["points"], key=lambda p: abs((date.fromisoformat(p["date"]) - when).days))
    if proj["lapse_age"] and best["age"] >= proj["lapse_age"]:
        return Decimal(0)
    return Decimal(str(best["surrender"]))


def _reinvested(value, ended, when, rate):
    """Money paid out on `ended`, put back to work at `rate` % a year (held
    as is without a rate) until `when`."""
    if value is None or not rate or when <= ended:
        return value
    return value * (1 + rate / 100) ** (Decimal((when - ended).days) / 365)


def _keep_paying(per_month, first, when, rate):
    """`per_month` paid in every month from `first` until `when`, each growing
    at `rate` % a year: what it adds up to on `when`."""
    total, d, k = Decimal(0), first, 0
    while d < when:
        total += per_month * (1 + Decimal(rate or 0) / 100) ** (Decimal((when - d).days) / 365)
        k += 1
        d = add_months(first, k)
    return total


def savings_worth(user, today=None):
    """What the user's savings and investments are worth (bank balances and
    debts left out), now and in 1, 5, 10 and 20 years.

    "at": as planned: payments already committed (an RD's deposits, a chit's
    instalments, premiums) until each ends, and everything earned reinvested:
    a KSFE deposit renews itself when its chit ends, a maturing deposit goes
    back at the same rate, an FD's paid-out interest goes back in.
    "at_saving": the same, and the user keeps saving the same each month after
    an RD or chit ends (a new RD, a new chit). Amounts stay in each item's
    currency."""
    from .models import Investment
    from .policy_plan import build_plan
    today = today or date.today()
    whens = {str(y): add_months(today, 12 * y) for y in WORTH_YEARS}
    invs = list(Investment.objects.filter(user=user, is_active=True).prefetch_related("payments"))
    # A chit without its own deposit rate: its payout goes where the others' do.
    ksfe_rate = next((Decimal(i.deposit_rate) for i in invs if i.kind == "chit" and i.deposit_rate), None)
    items = []

    for inv in invs:
        s = summarize(inv, today)
        now = Decimal(s["worth"] or 0)
        at, note, saving = {}, "", None
        # The return a year: what it has earned (policies, from their statements),
        # what it's expected to earn (chits), or its own rate (deposits).
        ret, basis = None, ""
        if inv.kind == "chit":
            ret, basis = s.get("yearly_return"), "expected over the whole chit"
            at = {k: _chit_worth_at(inv, s, w, today) for k, w in whens.items()}
            if s.get("end_date"):
                end = date.fromisoformat(s["end_date"])
                own = Decimal(inv.deposit_rate) if inv.prized and inv.deposit_rate else None
                again = own or ksfe_rate
                at = {k: _reinvested(v, end, whens[k], again) for k, v in at.items()}
                note = f"paid out {end:%b %Y}" + (
                    f", deposit auto-renewed at {again.normalize()}%" if own else
                    f", then in a KSFE deposit at {again.normalize()}%" if again else ", then held")
                # Keep saving: a new chit after this one, the same each month, earning what this one does.
                grow = Decimal(s["yearly_return"]) if s.get("yearly_return") is not None else (again or 0)
                first = add_months(end, 1)
                saving = {k: at[k] + _keep_paying(Decimal(inv.payment), first, w, max(grow, Decimal(0)))
                          for k, w in whens.items()}
        elif inv.kind == "insurance":
            plan = build_plan(inv, today) if (inv.plan or {}).get("coi") else None
            if plan:
                at = {k: _insurance_worth_at(inv, plan, w) for k, w in whens.items()}
                mid = plan["projections"][len(plan["projections"]) // 2]["rate"]
                note = f"if cancelled then, at {mid}% a year"
                since = plan.get("since_start")
                if since and since.get("yearly_return") is not None:
                    ret, basis = f"{since['yearly_return']:.1f}", "so far on the premiums, after the cover, fees and tax"
            else:
                at = {k: Decimal(summarize(inv, w)["worth"] or 0) for k, w in whens.items()}
                note = f"at {inv.rate.normalize()}% a year"
                ret, basis = f"{inv.rate:.1f}", "the fund's expected growth, before the cover"
        else:                                          # RD, FD
            rate = Decimal(inv.rate)
            ret, basis = f"{inv.rate:.1f}", "its interest rate"
            if inv.kind == "fd" and inv.interest_payout:
                # Paid-out interest goes back in: the FD grows as if it compounded.
                at = {k: _reinvested(now, today, w, rate) for k, w in whens.items()}
                note = f"interest reinvested at {inv.rate.normalize()}%"
            else:
                at = {k: Decimal(summarize(inv, w)["worth"] or 0) for k, w in whens.items()}
            if s.get("maturity_date"):
                end = date.fromisoformat(s["maturity_date"])
                if not (inv.kind == "fd" and inv.interest_payout):
                    at = {k: _reinvested(v, end, whens[k], rate) for k, v in at.items()}
                note = (f"interest reinvested at {inv.rate.normalize()}%; matures {end:%b %Y}, then renewed"
                        if inv.kind == "fd" and inv.interest_payout
                        else f"matures {end:%b %Y}, then reinvested at {inv.rate.normalize()}%")
                if inv.kind == "rd":
                    # Keep saving: a new RD with the same deposit each month after this one matures.
                    per_month = Decimal(inv.payment) * PER_YEAR.get(inv.payment_frequency, 12) / 12                         if inv.payment_frequency not in STEP_DAYS else Decimal(inv.payment) * 365 / STEP_DAYS[inv.payment_frequency] / 12
                    saving = {k: at[k] + _keep_paying(per_month, end, w, rate) for k, w in whens.items()}
        money = lambda d: {k: None if v is None else str(_money(v)) for k, v in d.items()}
        items.append({"name": inv.name, "kind": inv.kind, "currency": inv.currency, "now": str(_money(now)),
                      "at": money(at), "at_saving": money(saving) if saving else None, "note": note,
                      "return_pct": ret, "return_basis": basis})
    return {"years": list(WORTH_YEARS), "dates": {k: w.isoformat() for k, w in whens.items()}, "items": items}


def fund_forecast(user, today=None, years=3):
    """See _fund_forecast: a year ahead first (fast, and usually enough), then `years`."""
    today = today or date.today()
    return _fund_forecast(user, today, 1) or (_fund_forecast(user, today, years) if years > 1 else None)


def _fund_forecast(user, today, years):
    """When the emergency fund reaches its target, walking the real dates forward: the
    linked accounts' deposits (their Planner payments, or every deposit from the start
    date), the separate emergency savings transfer, and the bonus paycheque transfers.
    {"date", "months", "deposits", "bonus"}, or None when it's full or won't get there."""
    fund, linked = emergency_fund(user, today)
    if fund is None or fund.is_funded:
        return None
    end = add_months(today, 12 * years)
    bonuses = []
    adds = fund_deposits(user, today, end, bonuses)
    balance, need = Decimal(fund.current_balance), Decimal(fund.target_amount)
    n, bonus = 0, Decimal("0.00")
    path = [{"date": today.isoformat(), "balance": str(_money(balance))}]
    for d, amount, is_bonus in adds:
        balance += amount
        n += 1
        bonus += amount if is_bonus else 0
        if path[-1]["date"] == d.isoformat():
            path[-1]["balance"] = str(_money(balance))
        else:
            path.append({"date": d.isoformat(), "balance": str(_money(balance))})
        if balance >= need:
            return {"date": d.isoformat(), "months": months_between(today, d) + (1 if d.day > today.day else 0),
                    "deposits": n, "bonus": str(_money(bonus)), "path": path,
                    "next_bonus": bonuses[0] if bonuses else None}
    return None


def fund_deposits(user, today, end, bonuses=None):
    """[(date, CAD, bonus?)] going into the emergency fund after today up to `end`:
    the linked accounts' deposits (their Planner payments, or every deposit from the
    start date), the separate emergency savings transfer and the bonus paycheque transfers."""
    from .models import Investment
    from .schedule import payments
    invs = list(Investment.objects.filter(user=user, is_active=True, in_emergency_fund=True))
    rec_ids = {i.recurring_item_id for i in invs if i.recurring_item_id}
    rates = {}
    if any(i.currency != "CAD" for i in invs):
        from .fx import current_rates
        rates = current_rates(user)
    adds = []                                     # (date, CAD, bonus?)
    for e in payments(user, end, today, undated="careful", bonuses=bonuses):
        if e["date"] <= today or e["ticked"] or e["by_card"]:
            continue                              # today's and paid ones are in the balance
        kind = e["key"][0] if e["key"] else None
        rec = e["recurring_item"]
        if kind == "bonus_pay" or kind == "savings" or (rec is not None and rec.pk in rec_ids):
            adds.append((e["date"], -e["amount"], kind == "bonus_pay"))
    # Linked accounts without a Planner payment: their own deposit dates.
    for inv in invs:
        if inv.recurring_item_id or inv.kind not in ("rd", "portfolio") or not inv.payment:
            continue
        step = STEP_DAYS.get(inv.payment_frequency)
        last = add_months(inv.start_date, inv.months) if inv.months else end
        i, d = 0, inv.start_date
        while d <= min(end, last):
            if d > today and (not inv.months or d < last):
                cad = _to_cad(Decimal(inv.payment), inv.currency, rates)
                if cad:
                    adds.append((d, cad, False))
            i += 1
            d = inv.start_date + timedelta(days=step * i) if step else add_months(inv.start_date, i)
    adds.sort(key=lambda a: a[0])
    return [a for a in adds if a[0] <= end]
