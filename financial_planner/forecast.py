"""
The Forecast: what you'll pay and have, month by month for the next 12 months,
then year by year for the next 5 calendar years, in Canada (CAD) and in the
India account (INR).

Flat: today's pay and bills carry on, plus the changes the app already knows -
loans and EMIs ending, RDs/chits/premiums finishing, debts paid off (the
Planner moves the freed money to the next debt), booked trips (no pay while
away), one-month changes. Built on schedule.payments (the same list Cash flow
uses), so the first weeks match the Cash flow page.

India account (HomeAccount): the rupee payments go out of it; the transfers
from Canada come in (what those payments need, or a fixed amount a month); INR
RDs, FDs and chits pay out into it when they mature; below zero it uses the OD
and pays its interest.
"""
from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal
import re

D0 = Decimal("0.00")
MONTHS = 12
YEARS = 5


def _m(v):
    return Decimal(v).quantize(Decimal("0.01"))


def _s(v):
    return str(_m(v))


def _base(label):
    """'Salary (Mar 5)' / 'Phone (estimate)' -> 'Salary' / 'Phone', to add up a year."""
    return re.sub(r"\s*\((?:[A-Z][a-z]{2} \d{1,2}|estimate|moved to the [^)]*)\)\s*$", "", label).strip() or label


def _maturities(user, today, end):
    """[(date, label, amount, currency, investment id)] for investments paying out between today and end."""
    from .investments import summarize
    from .models import Investment
    out = []
    for inv in Investment.objects.filter(user=user, is_active=True):
        s = summarize(inv, today)
        if inv.kind in ("rd", "fd") and s.get("maturity_date") and s.get("maturity") and not s.get("matured"):
            d, amount = date.fromisoformat(s["maturity_date"]), Decimal(s["maturity"])
        elif inv.kind == "chit" and s.get("end_date"):
            d = date.fromisoformat(s["end_date"])
            if inv.prized:
                kept = Decimal(inv.deposit_amount or 0) if inv.deposit_where else D0
                amount = kept + Decimal(s.get("deposit_interest_at_end") or 0)
            else:
                amount = Decimal(inv.chit_value or 0)            # taken at the end
        elif inv.kind == "insurance" and s.get("maturity_date") and inv.maturity_value:
            d, amount = date.fromisoformat(s["maturity_date"]), Decimal(inv.maturity_value)
        else:
            continue
        if today <= d <= end and amount > 0:
            out.append((d, inv.name, _m(amount), inv.currency, inv.id))
    return out


KIND_LABEL = {"rd": "RD", "fd": "FD", "chit": "Chit", "insurance": "Policy"}


def _deposits(user, today, cur, linked):
    """Investments that can pay into the account, for the picker."""
    from .investments import summarize
    from .models import Investment
    out = []
    for inv in Investment.objects.filter(user=user, is_active=True, kind__in=KIND_LABEL).order_by("currency", "name"):
        s = summarize(inv, today)
        out.append({"id": inv.id, "name": inv.name, "type": KIND_LABEL[inv.kind], "currency": inv.currency,
                    "maturity_date": s.get("maturity_date") or s.get("end_date"),
                    "maturity": s.get("maturity") or (str(inv.maturity_value) if inv.maturity_value else None),
                    "matured": bool(s.get("matured")),
                    "linked": inv.id in linked if linked is not None else inv.currency == cur})
    return out


def _periods(today):
    months, (y, m) = [], (today.year, today.month)
    for _ in range(MONTHS):
        start = max(date(y, m, 1), today)
        months.append((f"{date(y, m, 1):%b %Y}", start, date(y, m, monthrange(y, m)[1]), (y, m)))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    years = [(str(yr), date(yr, 1, 1), date(yr, 12, 31), yr) for yr in range(today.year + 1, today.year + 1 + YEARS)]
    return months, years


def build(user, today=None):
    from django.utils import timezone
    from .cashflow import UNDATED, opening_balance, typed_today
    from .fx import current_rates
    from .models import Debt, HomeAccount, Investment
    from .schedule import payments
    today = today or timezone.localdate()
    months, years = _periods(today)
    end = years[-1][2]
    track = {}
    events = [e for e in payments(user, end + timedelta(days=31), today, undated=UNDATED, track=track)
              if not e["by_card"] and not e["ticked"]]
    home = HomeAccount.objects.filter(user=user).first()
    cur = home.currency if home else "INR"
    rate = Decimal(str(current_rates(user).get(cur) or 0)) or None          # units per CAD
    invest_recs = set(Investment.objects.filter(user=user).exclude(recurring_item=None)
                      .values_list("recurring_item_id", flat=True))
    debts = {d.id: d for d in Debt.objects.filter(user=user)}
    matures = _maturities(user, today, end)

    def kind(e):
        if e["amount"] > 0:
            return "income"
        if e["category"] in ("debt_min", "debt_extra") or e.get("debt") is not None:
            return "debts"
        rec = e.get("recurring_item")
        if (e["key"] and e["key"][0] in ("savings", "bonus_pay")) or e["category"] == "savings" \
                or (rec is not None and rec.pk in invest_recs):
            return "saving"
        return "bills"

    def home_amount(e):
        """What a rupee payment is in the home currency."""
        if e.get("original_amount") is not None:
            return Decimal(e["original_amount"])
        return _m(-e["amount"] * rate) if rate else D0

    fixed = bool(home and home.transfer_mode == "fixed" and home.monthly_transfer)
    fixed_cad = _m(Decimal(home.monthly_transfer) / rate) if fixed and rate else D0

    # Canada: run the balance through every payment (as Cash flow does), month by month.
    balance, _source, typed, *_ = opening_balance(user, today)
    if typed_today(typed, today):                          # today's pay is in the balance already
        events = [e for e in events if not (e["income"] and e["date"] == today)]
    by_month = {}
    for e in events:
        k = (e["date"].year, e["date"].month)
        by_month.setdefault(k, []).append(e)
    cal, y, m = {}, today.year, today.month
    india = Decimal(home.balance) - Decimal(home.od_used) if home else None
    linked = set(home.investments.values_list("id", flat=True)) if home else set()
    picked = bool(home and home.deposits_picked)
    od_fd = home.od_against if home and home.od_against_id and home.od_against.is_active else None
    od_ends = None
    if od_fd is not None:
        from .investments import summarize
        md = summarize(od_fd, today).get("maturity_date")
        od_ends = date.fromisoformat(md) if md else None

    def into_home(c, inv_id):
        """Pays into the account: picked by the user (none picked: every one in its currency)."""
        if od_fd is not None and inv_id == od_fd.id:
            return c == cur or bool(c == "CAD" and rate)      # the payout clears the OD in this account
        return (inv_id in linked and (c == cur or (c == "CAD" and rate))) if picked else c == cur

    def od_limit_in(y, m):
        """The OD limit that month: none once the FD it's taken against has matured."""
        if od_ends is not None and (y, m) >= (od_ends.year, od_ends.month):
            return D0
        return Decimal(home.od_limit)

    def to_home(amount, c):
        return amount if c == cur else _m(amount * rate)          # a Canadian one picked: converted
    while date(y, m, 1) <= end:
        rows = by_month.get((y, m), [])
        tot = {"income": D0, "bills": D0, "debts": D0, "saving": D0, "to_india": D0}
        low = balance
        inr_out = D0
        items = {}
        if fixed and rate:
            rows = [e for e in rows if e.get("original_currency") != cur]
            balance -= fixed_cad
            tot["to_india"] += fixed_cad
            tot["bills"] += fixed_cad
            items["Transfer to India"] = items.get("Transfer to India", D0) + fixed_cad
            low = min(low, balance)
        for e in rows:
            k = kind(e)
            tot[k] += abs(e["amount"])
            if e["amount"] < 0:
                items[_base(e["label"])] = items.get(_base(e["label"]), D0) + abs(e["amount"])
            if e.get("original_currency") == cur and e["amount"] < 0:
                tot["to_india"] += abs(e["amount"])
                inr_out += home_amount(e)
            balance += e["amount"]
            low = min(low, balance)
        if fixed:
            inr_out = sum((home_amount(e) for e in by_month.get((y, m), []) if e.get("original_currency") == cur
                           and e["amount"] < 0), D0)
        row = {**{k: _m(v) for k, v in tot.items()}, "canada_end": _m(balance), "canada_lowest": _m(low), "items": items}
        if home is not None:
            start = india
            transfer_in = Decimal(home.monthly_transfer) if fixed else inr_out
            mat = sum((to_home(a, c) for d, _, a, c, i in matures
                       if into_home(c, i) and (d.year, d.month) == (y, m)), D0)
            interest = _m(-india * Decimal(home.od_rate) / 100 / 12) if india < 0 and home.od_rate else D0
            india = india + transfer_in + mat - inr_out - interest
            row["india"] = {"start": _m(start), "transfers_in": _m(transfer_in), "maturities": _m(mat),
                            "payments": _m(inr_out), "od_interest": interest, "end": _m(india),
                            "over_od": bool(india < -od_limit_in(y, m)),
                            "below_min": bool(Decimal(home.min_balance) > 0 and min(start, india) < Decimal(home.min_balance))}
        cal[(y, m)] = row
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)

    def debts_at(y, m):
        """Debt owed (CAD) at the start of that month, from the Planner's own projection."""
        b = track.get((y, m), "missing")
        if b == "missing":
            return None
        if b is None:
            return sum((Decimal(d.current_balance) for d in debts.values() if d.is_active), D0)
        return sum((Decimal(v) for v in b.values()), D0)

    def roll(label, start, stop, keys):
        rows = [cal[k] for k in keys if k in cal]
        if not rows:
            return None
        out = {"label": label, "start": start.isoformat(), "end": stop.isoformat()}
        for k in ("income", "bills", "debts", "saving", "to_india"):
            out[k] = _s(sum((r[k] for r in rows), D0))
        out["net"] = _s(Decimal(out["income"]) - Decimal(out["bills"]) - Decimal(out["debts"]) - Decimal(out["saving"]))
        out["canada_end"] = _s(rows[-1]["canada_end"])
        out["canada_lowest"] = _s(min(r["canada_lowest"] for r in rows))
        ny, nm = (keys[-1][0] + 1, 1) if keys[-1][1] == 12 else (keys[-1][0], keys[-1][1] + 1)
        left = debts_at(ny, nm)
        out["debts_left"] = _s(left) if left is not None else None
        items = {}
        for r in rows:
            for name, v in r["items"].items():
                items[name] = items.get(name, D0) + v
        out["top_payments"] = [{"label": n, "amount": _s(v)} for n, v in sorted(items.items(), key=lambda x: -x[1])[:8]]
        if home is not None:
            ind = [r["india"] for r in rows]
            out["india"] = {"start": _s(ind[0]["start"]), "end": _s(ind[-1]["end"]),
                            "lowest": _s(min(min(i["start"], i["end"]) for i in ind)),
                            **{k: _s(sum((i[k] for i in ind), D0)) for k in ("transfers_in", "maturities", "payments", "od_interest")},
                            "over_od": any(i["over_od"] for i in ind), "below_min": any(i["below_min"] for i in ind)}
        return out

    month_rows = [roll(label, a, b, [k]) for label, a, b, k in months]
    year_rows = [roll(label, a, b, [(yr, mm) for mm in range(1, 13)]) for label, a, b, yr in years]

    # Milestones: loans and payments ending, debts paid off, maturities, booked trips.
    marks = []
    for e in events:
        if e.get("final") and e["date"] <= end:
            marks.append({"date": e["date"].isoformat(), "text": f"Last payment: {_base(e['label'])}", "kind": "ends"})
    keys = sorted(k for k in track if k <= (end.year, end.month))
    prev = None
    for k in keys:
        b = track[k] if track[k] is not None else {i: d.current_balance for i, d in debts.items() if d.is_active}
        if prev is not None:
            for i, v in prev.items():
                if Decimal(v) > 0 and Decimal(b.get(i, 0)) <= 0 and i in debts:
                    marks.append({"date": date(k[0], k[1], 1).isoformat(), "text": f"{debts[i].name} paid off", "kind": "debt"})
        prev = b
    for d, name, amount, c, i in matures:
        marks.append({"date": d.isoformat(), "text": f"{name} pays out {'₹' if c == 'INR' else '$' if c == 'CAD' else c + ' '}{amount:,.0f}"
                      + (f" into {home.name}" if home and into_home(c, i) else ""), "kind": "matures"})
    from .away import booked
    for left, back, dest in booked(user, today, end):
        marks.append({"date": left.isoformat(), "text": f"Away to {dest} until {back:%b} {back.day} (no pay those days)", "kind": "trip"})
    if od_fd is not None and od_ends is not None and today <= od_ends <= end:
        after = cal.get((od_ends.year, od_ends.month), {}).get("india")
        short = after is not None and Decimal(after["end"]) < 0
        marks.append({"date": od_ends.isoformat(), "kind": "warn" if short else "ends",
                      "text": f"The OD on {od_fd.name} closes as the FD matures" +
                              (f": the payout doesn't clear it, ₹{-Decimal(after['end']):,.0f} still owed" if short
                               else "; the payout clears what's used")})
    if home is not None and Decimal(home.min_balance) > 0:
        first = next(((k, r) for k, r in sorted(cal.items()) if r["india"]["below_min"]), None)
        if first:
            marks.append({"date": date(first[0][0], first[0][1], 1).isoformat(), "kind": "warn",
                          "text": f"{home.name} goes below its minimum balance of ₹{Decimal(home.min_balance):,.0f}"})
    marks.sort(key=lambda x: x["date"])
    seen, uniq = set(), []
    for x in marks:
        if (x["date"][:7], x["text"]) not in seen:
            seen.add((x["date"][:7], x["text"]))
            # What you'd have then: the bank (and India account) at the end of that month.
            at = cal.get((int(x["date"][:4]), int(x["date"][5:7])))
            if at:
                x["bank"] = _s(at["canada_end"])
                if at.get("india"):
                    x["india"] = _s(at["india"]["end"])
            uniq.append(x)

    return {
        "today": today.isoformat(), "rate": float(rate) if rate else None, "currency": cur,
        "home": None if home is None else {
            "id": home.id, "name": home.name, "currency": home.currency, "balance": _s(home.balance),
            "balance_date": home.balance_date.isoformat() if home.balance_date else None,
            "od_limit": _s(home.od_limit), "od_rate": str(home.od_rate), "transfer_mode": home.transfer_mode,
            "monthly_transfer": _s(home.monthly_transfer) if home.monthly_transfer is not None else None,
            "od_used": _s(home.od_used), "od_against": od_fd.id if od_fd else None,
            "od_ends": od_ends.isoformat() if od_ends else None, "account_type": home.account_type, "min_balance": _s(home.min_balance), "net": _s(Decimal(home.balance) - Decimal(home.od_used)),
            "investments": sorted(linked), "deposits": _deposits(user, today, cur, linked if picked else None)},
        "months": month_rows, "years": year_rows, "milestones": uniq,
        "assumptions": [
            "Pay and bills stay as they are today (no raises or price increases).",
            "Changes the app already knows are included: loans ending, RDs, chits and premiums finishing, "
            "debts paid off (the Planner moves that money to the next debt), booked trips, one-month changes.",
            "Card purchases aren't separate: what you spend on cards shows up as the card payments.",
            "Rupee amounts use today's exchange rate." if rate else "No exchange rate yet: open Investments once to load it.",
        ] + (["The India account gets what the rupee payments need each month, so it only changes with "
              "maturities and OD interest."] if home and not fixed else []),
    }


def find(result, when):
    """The month (YYYY-MM) or year (YYYY) row, or None."""
    if len(when) == 4:
        return next((r for r in result["years"] if r["label"] == when), None)
    y, m = int(when[:4]), int(when[5:7])
    label = f"{date(y, m, 1):%b %Y}"
    return next((r for r in result["months"] if r and r["label"] == label), None)
