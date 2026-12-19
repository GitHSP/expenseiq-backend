"""
Plan a vacation, money-wise: what the trip costs, what's due back home in Canada
while you're away, whether the emergency fund accounts (where the user saves for
trips) cover it on the day you leave, how it moves the citizenship date, and
general suggestions.

Fares and daily costs are rough typical figures (CAD return economy from a major
Canadian airport; daily spending per person in the local currency), always shown
as estimates. The user's own quote or daily budget replaces them.
General information only, never financial advice.
"""
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
import re
from types import SimpleNamespace

D0 = Decimal("0")
EXTRAS = Decimal("0.10")         # gifts, transfers, surprises
MAX_DAYS = 120
# Day-to-day spending you don't have while away (left out of the bills at home).
# Income that only comes while you're working there (tips, shifts): none while away.
from .away import WORK_INCOME  # noqa: E402
# Words that mean "the deposits into my emergency fund accounts" in a leave-out.
FUND_WORDS = re.compile(r"fund|deposit|saving|wealthsimple|tfsa|rrsp", re.I)
LOCAL_SPEND = re.compile(r"grocer|\bgas\b|fuel|petrol|dining|eating out|restaurant|coffee|take ?out|food|lunch|snack", re.I)

# key: (name, currency, (low, usual, peak) CAD return fare per person, daily per person in currency, peak months, aliases)
DESTINATIONS = {
    "india": ("India", "INR", (1300, 1700, 2400), 2500, {12, 1, 6, 7, 8},
              ["india", "kerala", "kochi", "cochin", "trivandrum", "thiruvananthapuram", "calicut", "kozhikode", "delhi",
               "mumbai", "bangalore", "bengaluru", "chennai", "hyderabad", "goa", "kolkata", "pune", "home country"]),
    "uae": ("the UAE", "AED", (1100, 1400, 1900), 400, {12, 1}, ["dubai", "uae", "abu dhabi", "emirates"]),
    "uk": ("the UK", "GBP", (800, 1100, 1500), 100, {6, 7, 8, 12}, ["uk", "london", "england", "scotland", "britain"]),
    "europe": ("Europe", "EUR", (850, 1150, 1600), 110, {6, 7, 8, 12},
               ["europe", "paris", "france", "italy", "rome", "spain", "germany", "portugal", "greece", "amsterdam",
                "netherlands", "switzerland", "ireland"]),
    "usa": ("the US", "USD", (350, 550, 800), 150, {7, 8, 12},
            ["usa", "us", "united states", "america", "new york", "florida", "orlando", "miami", "las vegas", "vegas",
             "california", "los angeles", "seattle", "chicago", "boston", "hawaii"]),
    "mexico": ("Mexico", "USD", (550, 800, 1100), 90, {12, 1, 2, 3}, ["mexico", "cancun", "puerto vallarta", "cabo"]),
    "caribbean": ("the Caribbean", "USD", (600, 900, 1300), 120, {12, 1, 2, 3},
                  ["caribbean", "cuba", "jamaica", "dominican", "punta cana", "bahamas", "aruba", "barbados"]),
    "philippines": ("the Philippines", "USD", (1300, 1600, 2100), 70, {12, 1}, ["philippines", "manila", "cebu"]),
    "se_asia": ("Southeast Asia", "USD", (1200, 1500, 2000), 70, {12, 1, 2},
                ["thailand", "bangkok", "vietnam", "bali", "indonesia", "singapore", "malaysia", "sri lanka"]),
    "australia": ("Australia", "AUD", (1600, 2000, 2700), 180, {12, 1}, ["australia", "sydney", "melbourne"]),
    "canada": ("Canada", "CAD", (300, 500, 750), 170, {7, 8, 12},
               ["vancouver", "toronto", "montreal", "calgary", "halifax", "banff", "quebec", "ottawa", "victoria",
                "jasper", "niagara", "within canada", "in canada"]),
}
SYMBOLS = {"INR": "₹", "USD": "US$", "GBP": "£", "EUR": "€", "AED": "AED ", "AUD": "A$", "CAD": "$"}


def find_destination(text):
    t = f" {str(text or '').lower()} "
    best = None
    for key, row in DESTINATIONS.items():
        for alias in row[5]:
            if f" {alias} " in t.replace(",", " ").replace(".", " ") and (best is None or len(alias) > best[1]):
                best = (key, len(alias))
    return best[0] if best else None


def _money(v):
    return Decimal(v).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def cad(v):
    v = Decimal(v)
    return f"{'-' if v < 0 else ''}${abs(v):,.0f}"


def local(v, currency):
    return f"{SYMBOLS.get(currency, currency + ' ')}{Decimal(v):,.0f}"


def _fund_on(user, fund, today, day):
    from .investments import fund_deposits
    return Decimal(fund.current_balance) + sum((a for d, a, _ in fund_deposits(user, today, day) if d <= day), D0)


BACK_DAYS = 14
DEFAULT_DAYS, MIN_DAYS, LONGEST_SUGGESTED = 14, 7, 30


UNPAID_NOTE = "My vacation time off is unpaid."
PAID_NOTE = "My vacation time off is paid."


def unpaid_default(user):
    """What the user told Aurora to remember about their time off: True (unpaid),
    False (paid) or None (not said)."""
    from assistant.models import Memory
    notes = Memory.objects.filter(user=user, text__in=(UNPAID_NOTE, PAID_NOTE)).order_by("-created_at").first()
    return None if notes is None else notes.text == UNPAID_NOTE


def remember_pay(user, unpaid):
    """Keep "my vacation is (not) paid" across chats, replacing the other note."""
    from assistant.models import Memory
    Memory.objects.filter(user=user, text__in=(UNPAID_NOTE, PAID_NOTE)).delete()
    Memory.objects.create(user=user, text=UNPAID_NOTE if unpaid else PAID_NOTE)


def afford_days(budget, tickets, per_day, lost_per_day=D0):
    """Days the budget covers: tickets and spending with the 10% extras, plus the pay
    missed each day when the time off is unpaid."""
    per = (1 + EXTRAS) * Decimal(per_day) + Decimal(lost_per_day)
    if per <= 0:
        return None
    left = Decimal(budget) - (1 + EXTRAS) * Decimal(tickets)
    return max(int(left / per), 0)


def pay_period(user, today):
    """(days between main paydays, main pay per payday): biweekly → 14."""
    from .schedule import paydays
    days = paydays(user, today, today + timedelta(days=70), today)
    gaps = sorted((b[0] - a[0]).days for a, b in zip(days, days[1:]))
    period = gaps[len(gaps) // 2] if gaps else 14
    amount = max((a for _, a in days), default=D0)
    return max(period, 1), amount


def _covered_on(user, fund, today, start, cost, horizon=365):
    """The first day from `start` the fund holds `cost`, within a year (else None)."""
    from .investments import fund_deposits
    balance = Decimal(fund.current_balance)
    for d, amount, _ in fund_deposits(user, today, start + timedelta(days=horizon)):
        balance += amount
        if d >= start and balance >= cost:
            return d.isoformat()
    return start.isoformat() if balance >= cost and start else None


def _suggest_length(user, destination, start, travellers, ticket, daily, daily_currency, today, skip, unpaid=False,
                    changes=None, extra_costs=None):
    """No return date: plan as many days as the fund covers (7 to 30), else two weeks."""
    probe = plan(user, destination, start, start + timedelta(days=DEFAULT_DAYS), travellers, ticket, daily,
                 daily_currency, today, skip, unpaid, changes, extra_costs)
    if not probe["ok"]:
        return probe
    f = probe["funding"]
    per_day = Decimal(probe["spending"]["cad"]) / DEFAULT_DAYS
    fits = afford_days(Decimal(f["at_leave"]), Decimal(probe["tickets"]["total"]), per_day,
                       Decimal(probe["pay"]["lost_per_day"])) if f else None
    days = DEFAULT_DAYS if fits is None else max(MIN_DAYS, min(fits, LONGEST_SUGGESTED))
    out = plan(user, destination, start, start + timedelta(days=days), travellers, ticket, daily,
               daily_currency, today, skip, unpaid, changes, extra_costs)
    if out["ok"]:
        out["suggested_days"] = {"days": days, "fits": fits,
                                 "why": ("what the fund covers" if fits is not None and MIN_DAYS <= fits <= LONGEST_SUGGESTED
                                         else f"the fund covers {fits} days; this shows {LONGEST_SUGGESTED}" if fits and fits > LONGEST_SUGGESTED
                                         else "the shortest trip worth the fare; the fund doesn't cover it yet" if fits is not None
                                         else "no emergency fund set up, so two weeks")}
    return out


def _citizenship(user, start, end, today):
    from .citizen_models import CitizenProfile, Stay, Trip
    from .citizenship import earliest
    profile = CitizenProfile.objects.filter(user=user).first()
    if not profile or not profile.pr_date:
        return None
    trips, stays = list(Trip.objects.filter(user=user)), list(Stay.objects.filter(user=user))
    if any(t.left <= start and (t.returned or start) >= end for t in trips):
        return None                                      # already in the record
    before = earliest(profile, trips, stays, today)
    after = earliest(profile, trips + [SimpleNamespace(left=start, returned=end)], stays, today)
    return {"away_days": max((end - start).days - 1, 0),
            "before": before.isoformat() if before else None, "after": after.isoformat() if after else None}


def plan(user, destination, start, end, travellers=1, ticket=None, daily=None, daily_currency=None, today=None,
         skip=None, unpaid=False, changes=None, extra_costs=None):
    """The whole plan as a dict (amounts as strings, CAD unless named). Edits to this
    plan only (the Planner itself is never changed):
      skip: names of bills (or fund deposits) to leave out;
      changes: [{"name": "credit cards" | a bill's name, "amount": 50 | "minimum"}];
      extra_costs: [{"label": "Gifts", "amount": 300}] added to the trip cost."""
    if end is None and start is not None:
        return _suggest_length(user, destination, start, travellers, ticket, daily, daily_currency, today, skip, unpaid,
                               changes, extra_costs)
    skip = [w.strip().lower() for w in (skip or []) if str(w).strip()]
    skip_hit = set()
    from django.utils import timezone
    from .fx import current_rates
    from .investments import emergency_fund
    from .models import Debt
    from .schedule import payments, paydays
    today = today or timezone.localdate()
    key = destination if destination in DESTINATIONS else find_destination(destination)
    if key is None:
        return {"ok": False, "message": "Which country or city? I know typical costs for India, the US, the UK, Europe, "
                                        "the UAE, Mexico, the Caribbean, the Philippines, Southeast Asia, Australia "
                                        "and trips within Canada."}
    if end <= start:
        return {"ok": False, "message": "The return date has to be after the day you leave."}
    if start < today:
        return {"ok": False, "message": "That trip starts in the past. Which dates are you planning?"}
    if (end - start).days > MAX_DAYS:
        return {"ok": False, "message": f"That's over {MAX_DAYS} days. For a long stay, plan it in parts."}
    name, cur, fares, per_day, peak_months, _ = DESTINATIONS[key]
    travellers = max(1, min(int(travellers or 1), 9))
    days = (end - start).days
    rates = current_rates(user) if cur != "CAD" or (daily_currency and daily_currency != "CAD") else {}

    # Tickets.
    peak = start.month in peak_months or end.month in peak_months
    if ticket:
        per_ticket, ticket_source = _money(Decimal(str(ticket))), "yours"
    else:
        per_ticket, ticket_source = Decimal(fares[2] if peak else fares[1]), "estimate"
    tickets = per_ticket * travellers

    # Spending there.
    if daily:
        d_cur = (daily_currency or "CAD").upper()
        d_amount, d_source, d_total = Decimal(str(daily)), "yours", Decimal(str(daily)) * days
    else:
        d_cur, d_amount, d_source = cur, Decimal(per_day * travellers), "estimate"
        d_total = d_amount * days
    rate = Decimal(str(rates.get(d_cur))) if d_cur != "CAD" and rates.get(d_cur) else None
    if d_cur != "CAD" and rate is None:
        return {"ok": False, "message": f"I don't have today's {d_cur} rate yet. Open the Investments page once, then ask again."}
    spending = _money(d_total / rate) if rate else _money(d_total)
    extras = _money((tickets + spending) * EXTRAS)
    added = []
    for c in extra_costs or []:
        try:
            amount = _money(Decimal(str(c.get("amount"))))
        except Exception:
            continue
        if amount > 0:
            added.append({"label": str(c.get("label") or "Other").strip()[:60] or "Other", "amount": str(amount)})
    added_total = sum((Decimal(c["amount"]) for c in added), D0)
    trip = _money(tickets + spending + extras + added_total)

    # Back home while away: bills and paycheques from the day you leave to the day you're back.
    # Unpaid time off: each paycheque that pays for days away is cut by those days.
    period, main_pay = pay_period(user, today)
    lost = [D0]

    def paid(day, amount):
        if not unpaid:
            return amount
        first = day - timedelta(days=period - 1)                 # the days this paycheque pays for
        off = max((min(day, end) - max(first, start)).days + 1, 0)
        cut = _money(amount * min(off, period) / period)
        lost[0] += cut
        return amount - cut

    # Deposits into the emergency fund accounts aren't bills: listed apart (they still
    # leave chequing, so they count when checking the paycheques cover everything).
    from .models import Investment
    fund_items = set(Investment.objects.filter(user=user, is_active=True, in_emergency_fund=True)
                     .exclude(recurring_item=None).values_list("recurring_item_id", flat=True))

    def to_fund(e, kind):
        return kind in ("savings", "bonus_pay") or (e["recurring_item"] is not None and e["recurring_item"].pk in fund_items)

    edits = []
    for c in changes or []:
        name = str(c.get("name") or "").strip().lower()
        to = c.get("amount")
        if not name or to in (None, ""):
            continue
        if str(to).strip().lower() in ("min", "minimum", "minimums", "the minimum"):
            to = "minimum"
        else:
            try:
                to = _money(Decimal(str(to).replace("$", "").replace(",", "")))
            except Exception:
                continue
        edits.append([name, to, False])
    CARDS = re.compile(r"^(?:all )?(?:the )?(?:credit )?cards?(?: payments?)?$|^credit cards?(?: payments?)?$")

    def changed(e, row):
        """This plan's own amount for a bill, if the user asked to change it."""
        debt = e.get("debt")
        for ed in edits:
            name, to = ed[0], ed[1]
            hit = (name in e["label"].lower()
                   or (CARDS.match(name) and debt is not None and debt.debt_type == "credit_card")
                   or (debt is not None and name in debt.name.lower()))
            if not hit:
                continue
            if to == "minimum":
                if debt is None:
                    continue
                to = _money(min(Decimal(debt.minimum_payment), Decimal(row["amount"])))
            ed[2] = True
            if to != Decimal(row["amount"]):
                row["was"], row["amount"] = row["amount"], str(to)
            return row
        return row

    bills, pay, skipped, mine, saving, no_pay = [], [], [], [], [], []
    for e in payments(user, end, today, undated="careful", away_skip=(start, end)):
        if not (start <= e["date"] <= end) or e["by_card"]:
            continue
        kind = e["key"][0] if e["key"] else None
        row = {"date": e["date"].isoformat(), "label": re.sub(r"\s*\(.*?\)", "", e["label"]).strip() or e["label"],
               "amount": str(_money(abs(e["amount"])))}
        if e["amount"] > 0 and (WORK_INCOME.search(e["label"]) or any(w in e["label"].lower() for w in skip)):
            skip_hit |= {w for w in skip if w in e["label"].lower()}
            no_pay.append(row)                             # tips etc.: you're not working
        elif e["amount"] > 0:
            row["full"], row["amount"] = row["amount"], str(_money(paid(e["date"], e["amount"])))
            pay.append(row)
        elif to_fund(e, kind) and not any(w in e["label"].lower() or FUND_WORDS.search(w) for w in skip):
            saving.append(row)
        elif to_fund(e, kind):
            skip_hit |= {w for w in skip if w in e["label"].lower() or FUND_WORDS.search(w)}
            mine.append(row)
        elif any(w in e["label"].lower() for w in skip):
            skip_hit |= {w for w in skip if w in e["label"].lower()}
            mine.append(row)
        elif LOCAL_SPEND.search(e["label"]):
            skipped.append(row)
        else:
            bills.append(changed(e, row))
    bills_total = sum((Decimal(b["amount"]) for b in bills), D0)
    pay_total = sum((Decimal(p["amount"]) for p in pay), D0)
    saving_total = sum((Decimal(b["amount"]) for b in saving), D0)
    home_short = max(bills_total + saving_total - pay_total, D0)

    # The first two weeks back: bills (day-to-day spending included again) and paycheques.
    back_end = end + timedelta(days=BACK_DAYS)
    back_bills, back_pay, back_saving = [], [], []
    for e in payments(user, back_end, today, undated="careful", away_skip=(start, end)):
        if not (end < e["date"] <= back_end) or e["by_card"]:
            continue
        kind = e["key"][0] if e["key"] else None
        row = {"date": e["date"].isoformat(), "label": re.sub(r"\s*\(.*?\)", "", e["label"]).strip() or e["label"],
               "amount": str(_money(abs(e["amount"])))}
        if e["amount"] > 0:
            row["full"], row["amount"] = row["amount"], str(_money(paid(e["date"], e["amount"])))
            back_pay.append(row)
        elif to_fund(e, kind):
            back_saving.append(row)
        else:
            back_bills.append(changed(e, row))
    back_bills_total = sum((Decimal(b["amount"]) for b in back_bills), D0)
    back_pay_total = sum((Decimal(b["amount"]) for b in back_pay), D0)
    back_saving_total = sum((Decimal(b["amount"]) for b in back_saving), D0)
    back = {"until": back_end.isoformat(), "bills": back_bills, "bills_total": str(_money(back_bills_total)),
            "to_fund": back_saving, "to_fund_total": str(_money(back_saving_total)),
            "paycheques": back_pay, "pay_total": str(_money(back_pay_total)),
            "short": str(_money(max(back_bills_total + back_saving_total - back_pay_total, D0)))}

    # Paying for it from the emergency fund accounts.
    fund, _linked = emergency_fund(user, today)
    funding = None
    per_day = spending / days if days else D0                    # CAD a day there
    if fund is not None:
        at_leave = _fund_on(user, fund, today, start)
        at_return = _fund_on(user, fund, today, end) - trip      # deposits carry on while you're away
        book_by = max(today, start - timedelta(days=75))
        at_booking = _fund_on(user, fund, today, book_by)
        after = at_leave - trip
        n_pay = len([d for d, _ in paydays(user, today + timedelta(days=1), start - timedelta(days=1), today)])
        short = max(trip - at_leave, D0)
        target = Decimal(fund.target_amount)
        funding = {"now": str(_money(fund.current_balance)), "at_leave": str(_money(at_leave)),
                   "target": str(_money(target)), "after_trip": str(_money(after)),
                   "after_percent": float(round(after / target * 100)) if target else None,
                   "short": str(_money(short)), "paycheques": n_pay,
                   "per_paycheque": str(_money(short / n_pay)) if short and n_pay else None,
                   "book_by": book_by.isoformat(), "book_now": book_by == today, "at_booking": str(_money(at_booking)),
                   "at_return": str(_money(at_return)),
                   "at_return_percent": float(round(at_return / target * 100)) if target else None}
        if short:
            fits = afford_days(at_leave, tickets, per_day, main_pay / period if unpaid else D0)
            funding["fits_days"] = fits                            # what the fund covers, same dates otherwise
            funding["covered_on"] = _covered_on(user, fund, today, start, trip)

    citizenship = _citizenship(user, start, end, today) if cur != "CAD" else None

    # Suggestions (general information).
    tips = []
    ahead = (start - today).days
    if ticket_source == "estimate":
        if ahead > 120:
            tips.append(f"Fares to {name} are usually best about 2–4 months ahead: watch prices from "
                        f"{_d(start - timedelta(days=120))} and aim to book by {_d(start - timedelta(days=60))}.")
        elif ahead > 45:
            tips.append("Book soon: fares usually climb in the last 6–8 weeks. A price alert on Google Flights helps.")
        else:
            tips.append("It's close to departure, when fares usually climb; if you see a fair price, book it.")
    if peak:
        tips.append(f"Your dates fall in {name}'s busy season, so fares run higher; moving the trip by a week or two "
                    "outside it can save a few hundred dollars a ticket.")
    if Debt.objects.filter(user=user, is_active=True, debt_type="credit_card").exists():
        tips.append("If the tickets go on a credit card, pay that charge in full from the fund before the statement "
                    "date, so it adds no interest and doesn't push your card usage up.")
    if cur != "CAD":
        tips.append("Cards usually add a ~2.5% foreign transaction fee abroad; a card without that fee, or sending "
                    f"{'rupees' if cur == 'INR' else 'money'} ahead with a transfer service, usually costs less.")
    if bills:
        tips.append(f"Set up autopay (or pay early) for the {len(bills)} bill{'s' if len(bills) != 1 else ''} due "
                    "while you're away, so nothing is missed from abroad.")
    if funding and funding["after_percent"] is not None and Decimal(funding["after_trip"]) >= 0 and funding["after_percent"] < 50:
        tips.append(f"The trip leaves the emergency fund at about {funding['after_percent']:.0f}% of its target; "
                    "plan to rebuild it after you're back.")
    if funding and funding.get("fits_days") is not None:
        fits = funding["fits_days"]
        if fits >= 5:
            tips.append(f"What the fund will hold by {_d(start)} covers about {fits} days rather than {days}; "
                        f'say "for {fits} days" to see that plan.')
        else:
            tips.append(f"By {_d(start)} the fund won't cover even the tickets and a short stay.")
        if funding.get("covered_on"):
            tips.append(f"Leaving on {_d(funding['covered_on'])} or later, the fund covers the whole {days}-day trip "
                        "(your deposits keep adding up).")
    if saving and home_short:
        tips.append(f"While you're away, {cad(saving_total)} goes from chequing into your emergency fund accounts. "
                    "Pausing those deposits for the trip would cover part of the gap in chequing (the fund then grows a bit slower).")
    if Decimal(back["short"]):
        tips.append(f"In the two weeks after you're back, bills are {cad(back['short'])} more than the paycheques: "
                    "keep that in chequing too, or plan to come back just after a payday.")
    if cur != "CAD":
        tips.append("Get travel medical insurance: provincial health coverage pays very little outside Canada.")

    return {
        "ok": True, "destination": name, "start": start.isoformat(), "end": end.isoformat(), "days": days,
        "travellers": travellers, "peak": peak,
        "tickets": {"per_person": str(per_ticket), "total": str(_money(tickets)), "source": ticket_source,
                    "range": [fares[0], fares[2]]},
        "spending": {"daily": str(d_amount), "currency": d_cur, "total_local": str(_money(d_total)),
                     "cad": str(spending), "source": d_source, "rate": float(rate) if rate else None},
        "extras": str(extras), "extra_costs": added, "trip_total": str(trip),
        "home": {"left_out": skipped, "left_out_by_you": mine, "not_found": [w for w in skip if w not in skip_hit] + [ed[0] for ed in edits if not ed[2]],
                 "changed": [{"name": ed[0], "to": "minimum" if ed[1] == "minimum" else str(ed[1])} for ed in edits if ed[2]], "bills": bills, "bills_total": str(_money(bills_total)),
                 "to_fund": saving, "to_fund_total": str(_money(saving_total)), "paycheques": pay,
                 "no_income": no_pay, "no_income_total": str(_money(sum((Decimal(r["amount"]) for r in no_pay), D0))),
                 "pay_total": str(_money(pay_total)), "short": str(_money(home_short))},
        "pay": {"unpaid": bool(unpaid), "period_days": period, "lost": str(_money(lost[0])),
                "lost_per_day": str(_money(main_pay / period)) if unpaid else "0.00"},
        "ready_total": str(_money(trip + home_short + max(back_bills_total + back_saving_total - back_pay_total, D0))),
        "funding": funding, "back": back, "citizenship": citizenship, "suggestions": tips,
        "booked": _booked_id(user, start, end),
        "note": "Fares and daily costs are typical estimates; replace them with your real quote and budget.",
    }


def _booked_id(user, start, end):
    from .citizen_models import Trip
    t = Trip.objects.filter(user=user, left=start, returned=end).first()
    return t.id if t else None


def chart(p):
    """The plan as a card for the chat (frontend VacationPlan): the whole plan, plus
    the cost rows and headline the chart card uses."""
    rows = [{"label": "Tickets", "amount": float(p["tickets"]["total"])},
            {"label": f"Spending in {p['destination'].replace('the ', '')}", "amount": float(p["spending"]["cad"])},
            {"label": "Extras (10%)", "amount": float(p["extras"])}] + [
            {"label": c["label"], "amount": float(c["amount"])} for c in p.get("extra_costs") or []]
    return {"kind": "vacation", "type": "plan", "title": f"Trip to {p['destination']}", "x": "label",
            "series": [{"key": "amount", "name": "Cost"}], "data": rows, "unit": "$",
            "headline": {"label": "Trip cost", "value": float(p["trip_total"]),
                         "sub": f"{p['days']} days · {p['travellers']} {'person' if p['travellers'] == 1 else 'people'}"},
            "plan": p}


def summary(p):
    """A short reply to go with the plan card."""
    f, h = p["funding"], p["home"]
    people = f"{p['travellers']} {'person' if p['travellers'] == 1 else 'people'}"
    end = date.fromisoformat(p["end"])
    out = [f"**{p['destination'][0].upper() + p['destination'][1:]}, {_d(p['start'])} – {_d(p['end'])}, {end.year}** "
           f"({p['days']} days, {people}): about **{cad(p['trip_total'])}** for the trip."]
    if f:
        if Decimal(f["short"]):
            out.append(f"Your emergency fund accounts should hold {cad(f['at_leave'])} by {_d(p['start'])}, so you're "
                       f"**{cad(f['short'])} short**" + (f": about **{cad(f['per_paycheque'])}** more from each of your "
                       f"{f['paycheques']} paycheques before you leave covers it." if f["per_paycheque"] else "."))
        else:
            out.append(f"Your emergency fund accounts should hold {cad(f['at_leave'])} by {_d(p['start'])}: enough for the trip.")
    if Decimal(h["short"]):
        out.append(f"Bills in Canada while you're away come to {cad(h['bills_total'])}"
                   + (f" (plus {cad(h['to_fund_total'])} into your fund accounts)" if Decimal(h.get("to_fund_total") or 0) else "")
                   + f"; keep **{cad(h['short'])}** "
                   "in chequing to cover them.")
    elif h["bills"]:
        out.append("Your paycheques cover the bills due while you're away.")
    if p.get("pay", {}).get("unpaid"):
        out.append(f"Unpaid time off: about **{cad(p['pay']['lost'])}** less pay, taken off the paycheques that cover "
                   "your days away (including the first one after you're back).")
    if Decimal(p.get("ready_total") or 0) > Decimal(p["trip_total"]):
        out.append(f"All in, with the bills while you're away and your first two weeks back: **{cad(p['ready_total'])}** to have ready.")
    sd = p.get("suggested_days")
    if sd:
        out[0] += f" You didn't say how long, so this plans **{sd['days']} days** ({sd['why']})."
    if f and f.get("at_return") is not None and not Decimal(f["short"]):
        out.append(f"When you're back on {_d(p['end'])}, the fund should have about {cad(f['at_return'])}"
                   + (f" ({f['at_return_percent']:.0f}% of its target)." if f.get("at_return_percent") is not None else "."))
    if f and f.get("fits_days") is not None and f["fits_days"] >= 5:
        out.append(f"What the fund will hold covers about **{f['fits_days']} days**"
                   + (f", or the full trip if you leave on {_d(f['covered_on'])}." if f.get("covered_on") else "."))
    b = p.get("back") or {}
    if b.get("bills"):
        out.append(f"First two weeks back (to {_d(b['until'])}): {cad(b['bills_total'])} in bills"
                   + (f" and {cad(b['pay_total'])} in paycheques" if b.get("paycheques") else "")
                   + (f"; keep **{cad(b['short'])}** for it." if Decimal(b["short"]) else ", covered."))
    if h.get("no_income"):
        out.append(f"Not counted while you're away: {', '.join(sorted({r['label'] for r in h['no_income']}))} "
                   f"({cad(h['no_income_total'])}), since you won't be working.")
    mine = sorted({b["label"] for b in h.get("left_out_by_you") or []})
    if mine:
        out.append(f"Left out of this plan only (your Planner isn't changed): {', '.join(mine)}.")
    ch = [b for b in h["bills"] + (p.get("back") or {}).get("bills", []) if b.get("was")]
    if ch:
        out.append("Changed in this plan only (your Planner isn't changed): " + ", ".join(
            f"{b['label']} {cad(b['amount'])} (was {cad(b['was'])})" for b in ch[:6]) + (f", +{len(ch) - 6} more" if len(ch) > 6 else "") + ".")
    if p.get("extra_costs"):
        out.append("Added to the trip cost: " + ", ".join(f"{c['label']} {cad(c['amount'])}" for c in p["extra_costs"]) + ".")
    for w in h.get("not_found") or []:
        out.append(f"I couldn't find a bill matching \"{w}\" while you're away.")
    hints = []
    if p["tickets"]["source"] == "estimate":
        hints.append('"ticket is $1,450"')
    if p["spending"]["source"] == "estimate":
        hints.append('"budget ₹2000 a day"' if p["spending"]["currency"] == "INR" else '"budget $150 a day"')
    if hints:
        out.append(f"The fare and daily costs are estimates; say {' or '.join(hints)} to use your own.")
    return out[0] + ("\n\n" + "\n".join(f"- {x}" for x in out[1:]) if len(out) > 1 else "")


def _d(d):
    d = date.fromisoformat(d) if isinstance(d, str) else d
    return f"{d:%b} {d.day}"


def reply(p):
    """The plan as a chat reply."""
    t, s, f, h, c = p["tickets"], p["spending"], p["funding"], p["home"], p["citizenship"]
    people = f"{p['travellers']} {'person' if p['travellers'] == 1 else 'people'}"
    start, end = date.fromisoformat(p["start"]), date.fromisoformat(p["end"])
    lines = [f"**Trip to {p['destination']}: {_d(p['start'])} – {_d(p['end'])}, {end.year} ({p['days']} days, {people})**", "",
             f"**Trip cost: {cad(p['trip_total'])}**"]
    if t["source"] == "estimate":
        each = f"{cad(t['per_person'])} return each, " if p["travellers"] > 1 else "return, "
        lines.append(f"- Tickets: {cad(t['total'])} ({each}a typical {'busy-season ' if p['peak'] else ''}fare; "
                     f"usually {cad(t['range'][0])}–{cad(t['range'][1])} a person). "
                     'Found a real fare? Say "ticket is $1,450".')
    else:
        each = f"{cad(t['per_person'])} each, " if p["travellers"] > 1 else ""
        lines.append(f"- Tickets: {cad(t['total'])} ({each}your quote)")
    daily = local(s["daily"], s["currency"])
    lines.append(f"- Spending there: {daily} a day × {p['days']} days = {local(s['total_local'], s['currency'])}"
                 + (f" ≈ {cad(s['cad'])}" if s["currency"] != "CAD" else "")
                 + (" (a typical amount; say \"budget ₹3000 a day\" to change it)" if s["source"] == "estimate" else ""))
    lines.append(f"- Extras, 10% (gifts, transfers, surprises): {cad(p['extras'])}")
    for x in p.get("extra_costs") or []:
        lines.append(f"- {x['label']}: {cad(x['amount'])} (added by you)")
    lines += ["", f"**Back home while you're away**"]
    if h["bills"]:
        lines.append(f"- Bills due: {cad(h['bills_total'])} (" + ", ".join(
            f"{b['label']} {cad(b['amount'])}{' (was ' + cad(b['was']) + ')' if b.get('was') else ''} {_d(b['date'])}" for b in h["bills"][:5])
                     + (f", +{len(h['bills']) - 5} more" if len(h["bills"]) > 5 else "") + ")")
    else:
        lines.append("- No bills fall due while you're away.")
    if h.get("left_out_by_you"):
        lines.append("- Left out as you asked (only in this plan): " + ", ".join(sorted({b["label"] for b in h["left_out_by_you"]})))
    if h["left_out"]:
        names = sorted({b["label"] for b in h["left_out"]})
        lines.append(f"- Left out: {', '.join(names)} (day-to-day spending you won't have while away)")
    if h["paycheques"]:
        lines.append(f"- Paycheques then: {cad(h['pay_total'])} ({len(h['paycheques'])}), if your time off is paid")
    if Decimal(h["short"]):
        lines.append(f"- !!Keep {cad(h['short'])} extra in chequing!! to cover the bills while you're away")
    elif h["bills"]:
        lines.append("- Your paycheques cover them.")
    if f:
        lines += ["", "**Paying for it (emergency fund accounts)**",
                  f"- By {_d(p['start'])}: {cad(f['at_leave'])} (now {cad(f['now'])})"]
        if Decimal(f["short"]):
            lines.append(f"- !!Short {cad(f['short'])}!!" + (
                f": put aside about {cad(f['per_paycheque'])} more from each of your {f['paycheques']} paycheques before you leave."
                if f["per_paycheque"] else "."))
        else:
            lines.append(f"- After the trip: {cad(f['after_trip'])} left of the {cad(f['target'])} target"
                         + (f" ({f['after_percent']:.0f}%)" if f["after_percent"] is not None else ""))
        if t["source"] == "estimate" and not f["book_now"]:
            lines.append(f"- Booking around {_d(f['book_by'])}: about {cad(f['at_booking'])} in the fund then")
    if c:
        line = f"**Citizenship:** {c['away_days']} days outside Canada"
        if c["before"] and c["before"] == c["after"]:
            line += "; your earliest application date doesn't change."
        elif c["before"]:
            line += (f"; your earliest application date moves from {_d(c['before'])}, {c['before'][:4]} to "
                     + (f"{_d(c['after'])}, {c['after'][:4]}." if c["after"] else "beyond 6 years from now."))
        else:
            line += "."
        lines += ["", line + " Add the trip to your Citizenship record once it's booked."]
    if p["suggestions"]:
        lines += ["", "**Suggestions**"] + [f"- {x}" for x in p["suggestions"]]
    return "\n".join(lines)


# ── Reading a request: "plan my vacation to India Mar 3 to Mar 24, ticket $1450, ₹3000 a day" ──

_M = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
_ORD = r"(?:st|nd|rd|th)?"
_DATE = re.compile(
    rf"(?P<iso>(?P<iy>\d{{4}})-(?P<im>\d{{1,2}})-(?P<id>\d{{1,2}}))"
    rf"|(?P<md>\b(?P<md_m>{_M})\s+(?P<md_d>\d{{1,2}}){_ORD}\b(?:,?\s*(?P<md_y>\d{{4}}))?"
    rf"(?:\s*(?:-|–|to|until|till|through)\s*(?P<md_to>\d{{1,2}}){_ORD}\b(?!\s*(?:days?|weeks?|nights?|people|persons|adults|[:$])))?)"
    rf"|(?P<dm>\b(?P<dm_d>\d{{1,2}}){_ORD}\s+(?:of\s+)?(?P<dm_m>{_M})(?:,?\s*(?P<dm_y>\d{{4}}))?)")
_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
_WORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6}
_DURATION = re.compile(r"\bfor\s+(\d+|a|an|one|two|three|four|five|six)\s*(day|week|month)s?\b")
_PEOPLE = re.compile(r"\b(\d|two|three|four|five|six)\s*(?:people|persons|adults|travell?ers|of us)\b")
_COUPLE = re.compile(r"\b(?:me|i) and my (?:wife|husband|partner|spouse|mom|mother|dad|father|friend|brother|sister|girlfriend|boyfriend)\b|\bwith my (?:wife|husband|partner|spouse)\b")
_TICKET = re.compile(r"\b(?:tickets?|fares?|flights?|air ?fare)\b[^\d$₹\n]{0,25}(?:\$|cad\s*|ca\$)?\s*(\d[\d,]*(?:\.\d+)?)\s*(k\b)?(?![\d,]*\s*(?:a|per|/)\s*day)")
_TICKET_TOTAL = re.compile(r"\b(?:total|for (?:both|all|us|the two|everyone))\b")
_DAILY = re.compile(r"(₹|rs\.?\s*|inr\s*|us\$|usd\s*|cad\s*|ca\$|\$|€|£|aed\s*)?\s*(\d[\d,]*(?:\.\d+)?)\s*(k\b)?\s*"
                    r"(inr|rupees|rs|usd|cad|eur|euros?|gbp|pounds?|aed|dirhams?)?\s*(?:a|per|/|each)\s*day\b")
_CUR = {"₹": "INR", "rs": "INR", "rs.": "INR", "inr": "INR", "rupees": "INR", "us$": "USD", "usd": "USD", "$": "CAD",
        "cad": "CAD", "ca$": "CAD", "€": "EUR", "eur": "EUR", "euro": "EUR", "euros": "EUR", "£": "GBP", "gbp": "GBP",
        "pound": "GBP", "pounds": "GBP", "aed": "AED", "dirham": "AED", "dirhams": "AED"}


def _num(s, k=None):
    v = Decimal(s.replace(",", ""))
    return v * 1000 if k else v


def _resolve(m, d, y, today, after=None):
    """A month and day as a date: the year given, else the next time it comes
    (after `after` for a return date)."""
    yr = int(y) if y else (after.year if after else today.year)
    try:
        out = date(yr, m, d)
        if not y and out < (after or today):
            out = date(yr + 1, m, d)
    except ValueError:
        return None
    return out


def parse_request(text, today):
    """What a message says about a trip: destination, start, end, travellers, ticket
    (per person), daily budget and its currency. Missing ones are None."""
    t = " ".join(str(text or "").lower().split())
    out = {"unpaid": True if _UNPAID.search(t) else (False if _PAID.search(t) else None), "skip": _skips(t), "destination": find_destination(t), "start": None, "end": None, "travellers": None,
           "ticket": None, "daily": None, "daily_currency": None}
    dates = []
    for m in _DATE.finditer(t):
        if m.group("iso"):
            try:
                dates.append(date(int(m.group("iy")), int(m.group("im")), int(m.group("id"))))
            except ValueError:
                pass
        elif m.group("md"):
            mon = _MONTHS.index(m.group("md_m")[:3]) + 1
            first = _resolve(mon, int(m.group("md_d")), m.group("md_y"), today, dates[0] if dates else None)
            if first:
                dates.append(first)
                if m.group("md_to"):
                    second = _resolve(mon, int(m.group("md_to")), None, today, first)
                    if second:
                        dates.append(second)
        else:
            mon = _MONTHS.index(m.group("dm_m")[:3]) + 1
            d = _resolve(mon, int(m.group("dm_d")), m.group("dm_y"), today, dates[0] if dates else None)
            if d:
                dates.append(d)
    if dates:
        out["start"] = dates[0]
        if len(dates) > 1:
            out["end"] = dates[1]
    dur = _DURATION.search(t)
    if dur and out["start"] and not out["end"]:
        n = int(dur.group(1)) if dur.group(1).isdigit() else _WORDS[dur.group(1)]
        out["end"] = out["start"] + timedelta(days=n * {"day": 1, "week": 7, "month": 30}[dur.group(2)])
    elif dur:
        n = int(dur.group(1)) if dur.group(1).isdigit() else _WORDS[dur.group(1)]
        out["days"] = n * {"day": 1, "week": 7, "month": 30}[dur.group(2)]
    ppl = _PEOPLE.search(t)
    if ppl:
        out["travellers"] = int(ppl.group(1)) if ppl.group(1).isdigit() else _WORDS[ppl.group(1)]
    elif _COUPLE.search(t):
        out["travellers"] = 2
    tk = _TICKET.search(t)
    if tk:
        out["ticket"] = _num(tk.group(1), tk.group(2))
        out["ticket_total"] = bool(_TICKET_TOTAL.search(t[tk.start():tk.end() + 30]))
    dl = _DAILY.search(t)
    if dl:
        out["daily"] = _num(dl.group(2), dl.group(3))
        sym = (dl.group(1) or dl.group(4) or "").strip().rstrip(".") or ""
        out["daily_currency"] = _CUR.get(sym) or _CUR.get(sym + ".") or None
    return out


_UNPAID = re.compile(r"\b(not paid|unpaid|no pay|without pay|isn'?t paid|is not paid|won'?t be paid|not a paid|no salary|leave without)\b")
_PAID = re.compile(r"\b(it'?s paid|is paid|paid vacation|paid leave|paid time off|with pay)\b")
_SKIP = re.compile(r"\b(?:leave out|leave off|exclude|excluding|without|skip|remove|ignore|not counting|"
                   r"don'?t (?:count|include|add)|do not (?:count|include|add))\s+(?:the\s+|my\s+|a\s+)?(.+)")
_SKIP_END = re.compile(r"\s+(?:from|in|for|of)\s+(?:the\s+|my\s+|this\s+)?(?:vacation|trip|plan|holiday)\b.*$|[.!?].*$")


def _skips(t):
    """ "leave out the transit pass and education loan" → ["transit pass", "education loan"]."""
    m = _SKIP.search(t)
    if not m:
        return None
    rest = _SKIP_END.sub("", m.group(1)).strip()
    names = [re.sub(r"^(?:the|my|a)\s+", "", x.strip()) for x in re.split(r",|\band\b|&", rest)]
    names = [re.sub(r"\s+(?:payments?|bills?)$", "", x).strip() for x in names]
    return [x for x in names if 2 < len(x) <= 40] or None


def merge(pieces, today):
    """Several messages about the same trip, later ones winning."""
    out = {}
    for text in pieces:
        p = parse_request(text, today)
        if p["start"] and not p["end"] and out.get("start") and out.get("end"):
            p["end"] = p["start"] + (out["end"] - out["start"])          # "leave mar 5 instead": same length
        if p.get("days") and out.get("start"):
            p["end"] = out["start"] + timedelta(days=p["days"])
        for k, v in p.items():
            if k == "skip" and v:
                out["skip"] = list(dict.fromkeys((out.get("skip") or []) + v))   # leave-outs add up
            elif v is not None and k not in ("days", "skip"):
                out[k] = v
    return out
