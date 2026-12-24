"""
Quick answers: the questions people ask most, answered straight from the
user's own figures, with no AI call. Free, instant, and the same every time.
answer(user, question) returns {"reply", "intent"} or None when the question
isn't one of these (then the AI takes it, if it's available).
"""
import re
from datetime import date, timedelta
from decimal import Decimal

from django.utils import timezone

D0 = Decimal("0")
SUGGESTIONS = [
    "When am I debt-free?",
    "What's due this week?",
    "How much did I spend this month?",
    "Which card should get the extra?",
    "How much can I still spend this month?",
    "How are my savings goals?",
    "What's my net worth?",
    "How much interest am I paying?",
    "What are my planned recurring payments?",
    "How much do I owe?",
    "What's my biggest expense this week?",
    "This month vs last month?",
    "When is my emergency fund full?",
    "How much can I afford to invest?",
    "Chart my spending by month",
    "Plan my vacation to India Mar 3 to Mar 24",
]


def money(v):
    v = Decimal(str(v or 0))
    return f"{'-' if v < 0 else ''}${abs(v):,.2f}"


def _month(question, today):
    """(YYYY-MM, label) from "last month" / a month name; this month otherwise."""
    q = question.lower()
    if "last month" in q or "previous month" in q:
        first = today.replace(day=1) - timedelta(days=1)
        return f"{first:%Y-%m}", f"in {first:%B}"
    for i, name in enumerate(("january", "february", "march", "april", "may", "june", "july", "august",
                              "september", "october", "november", "december"), 1):
        if re.search(rf"\b{name}\b|\b{name[:3]}\b", q):
            year = today.year if i <= today.month else today.year - 1
            return f"{year}-{i:02d}", f"in {name.title()}"
    return f"{today:%Y-%m}", "this month"


def _partial(user, ym, today):
    """A note when that month's statements aren't all uploaded yet."""
    from financial_planner.outlook import last_full_month
    full = last_full_month(user, today)
    return " (only part of that month's statements are uploaded so far)" if not full or ym > full else ""


# ── logging from chat: "spent $20 on gas", "paid $300 on RBC 7K", "undo" ──
# Plain patterns only; anything unclear is left for the AI (or gets a hint).

AMT = r"\$?\s?(\d{1,3}(?:,\d{3})+|\d+)(\.\d{1,2})?\s?(?:dollars|bucks|cad)?"
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
          "november", "december")
_WEEKDAY = r"(?:mon|tues?|wed(?:nes)?|thu(?:rs?)?|fri|sat(?:ur)?|sun)(?:day)?"
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*"
WHEN = (r"(?:\s+(today|yesterday|this morning|last night|tonight"
        rf"|(?:on\s+|last\s+)?{_WEEKDAY}"
        rf"|(?:on\s+)?{_MONTH}\s+\d{{1,2}}(?:st|nd|rd|th)?"
        rf"|(?:on\s+)?(?:the\s+)?\d{{1,2}}(?:st|nd|rd|th)\s+(?:of\s+)?{_MONTH}"
        r"|on\s+the\s+\d{1,2}(?:st|nd|rd|th)?"
        r"|(?:\d{1,2}|a|one|two|three|four|five|six) days? ago))?")
CHAT_NOTE = "Added in Aurora chat"
FILLER = re.compile(r"^(?:a|an|the|some|my)\s+", re.I)

# A first guess at the category when the user hasn't logged this name before.
GUESS = [
    (r"coffee|tim ?hortons|tims|starbucks|lunch|dinner|breakfast|food|restaurant|pizza|burger|uber ?eats|doordash|skip|snack|meal|takeout", "Food & Dining"),
    (r"grocer|walmart|costco|no ?frills|sobeys|loblaws|freshco|food basics|superstore|metro", "Household"),
    (r"\bgas\b|fuel|petro|esso|shell|uber|lyft|taxi|bus|presto|transit|train|parking|car wash", "Transport"),
    (r"smoke|cigarette|vape|tobacco|juul", "Smoke & Vape"),
    (r"beer|wine|liquor|lcbo|\bbar\b|drinks?|pub", "Drinks & Bars"),
    (r"movie|cinema|netflix|game|concert|tickets?", "Entertainment"),
    (r"gym|fitness|yoga", "Gym & Fitness"),
    (r"pharmacy|medicine|doctor|dentist|shoppers", "Medical & Health"),
    (r"haircut|salon|barber|laundry", "Personal Care & Beauty"),
    (r"clothes|shoes|shirt|amazon|shopping|dollarama", "Clothing & Shopping"),
    (r"gift|donation", "Gifts & Donations"),
    (r"phone|internet|hydro|bill", "Bills & Utilities"),
    (r"\brent\b", "Housing"),
    (r"book|course|tuition", "Education & Books"),
]
QUESTION = re.compile(r"\b(how|what|when|which|why|where|is|are|was|did|do|does|can|should)\b")


def _amount(whole, cents):
    return Decimal(whole.replace(",", "") + (cents or ""))


def _day(word, today):
    """The date a logged entry is for: today, yesterday, "on monday" / "last friday" (the
    latest one before today), "on dec 3" / "3rd of december" / "on the 3rd" (the latest
    one not after today), "2 days ago"."""
    w = (word or "").lower().strip()
    if not w or w in ("today", "this morning", "tonight"):
        return today
    if w in ("yesterday", "last night"):
        return today - timedelta(days=1)
    m = re.fullmatch(r"(\d{1,2}|a|one|two|three|four|five|six) days? ago", w)
    if m:
        n = {"a": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6}.get(m.group(1)) or int(m.group(1))
        return today - timedelta(days=n)
    w = re.sub(r"^(on|last)\s+", "", w)
    day_names = [d for d in DAYS if d.startswith(w[:3])]
    if day_names and not re.search(r"\d", w):
        back = (today.weekday() - DAYS.index(day_names[0])) % 7 or 7
        return today - timedelta(days=back)
    m = (re.fullmatch(r"([a-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?", w)
         or re.fullmatch(r"(?:the\s+)?(\d{1,2})(?:st|nd|rd|th)\s+(?:of\s+)?([a-z]+)", w))
    if m:
        a, b = m.groups()
        name, num = (a, b) if not a.isdigit() else (b, a)
        month = next((i for i, n in enumerate(MONTHS, 1) if n.startswith(name[:3])), None)
        if month:
            for year in (today.year, today.year - 1):
                try:
                    d = date(year, month, int(num))
                except ValueError:
                    return today
                if d <= today:
                    return d
    m = re.fullmatch(r"the\s+(\d{1,2})(?:st|nd|rd|th)?", w)
    if m:
        d, n = today, int(m.group(1))
        for _ in range(2):
            try:
                c = d.replace(day=n)
            except ValueError:
                c = None
            if c and c <= today:
                return c
            d = d.replace(day=1) - timedelta(days=1)
    return today


def _title(text):
    t = FILLER.sub("", text.strip(" .!,")).strip()
    return t[:1].upper() + t[1:] if t else ""


def _debts_matching(user, name):
    """Active debts whose name has every word typed ("rbc 7k" -> "RBC Visa 7K")."""
    from financial_planner.models import Debt
    words = [w for w in re.split(r"\W+", name.lower()) if w and w not in ("my", "the", "card", "credit")]
    if not words:
        return []
    return [d for d in Debt.objects.filter(user=user, is_active=True)
            if all(w in d.name.lower() for w in words)]


def _category(user, title):
    """What the user used last time for this name; otherwise a guess from the words."""
    from expenses.models import Expense
    last = Expense.objects.filter(user=user, title__iexact=title).order_by("-date", "-id").first()
    if last:
        return last.category
    low = title.lower()
    return next((cat for pattern, cat in GUESS if re.search(pattern, low)), "Other")


def _add_expense(user, title, amount, day, today):
    from activity.context import activity_context
    from expenses.models import Expense
    from expenses.statements_only import is_on
    if not title or amount <= 0:
        return None
    cat = _category(user, title)
    with activity_context(source="assistant"):
        Expense.objects.create(user=user, title=title[:255], amount=amount, category=cat, date=day, notes=CHAT_NOTE,
                               pending=is_on(user))
    when = "today" if day == today else f"on {day:%b} {day.day}"
    msg = f"Added {title}: {money(amount)} ({cat}) {when}."
    return {"reply": msg + ' Wrong? Say "undo", or change it on the Expenses page.', "intent": "log_expense",
            "actions": [{"tool": "add_expense", "input": {"title": title, "amount": str(amount)}, "message": msg}]}


CHAT_PAYMENT = "Paid by Aurora chat"


def _pay_debt(user, debt, amount, today):
    from activity.context import activity_context
    from financial_planner.models import ChecklistItem
    from financial_planner.services import recalculate_avalanche_order, sync_current_month, toggle_checklist_item
    before = debt.current_balance
    # This month's checklist line for the card: tick it with what was paid, as the app does.
    item = ChecklistItem.objects.filter(monthly_plan__user=user, monthly_plan__year=today.year,
                                        monthly_plan__month=today.month, linked_debt=debt,
                                        category="debt_min", is_completed=False).first()
    ticked = bool(item and item.amount)
    with activity_context(source="assistant"):
        if ticked:
            toggle_checklist_item(item, paid=amount)
        else:
            debt.current_balance = max(D0, debt.current_balance - amount)
            if debt.current_balance == D0:
                debt.is_active = False
                debt.paid_off_date = today
            debt.save()
        # What "undo" needs to put it back.
        from activity.context import log_activity
        log_activity(user, "debt", "chat_paid", debt.name, object_id=debt.pk,
                     details={"note": CHAT_PAYMENT, "amount": str(amount), "before": str(before),
                              "item": item.pk if ticked else None})
        recalculate_avalanche_order(user)
        sync_current_month(user)
    debt.refresh_from_db()
    msg = f"Recorded {money(amount)} paid on {debt.name}. Balance {money(before)} → {money(debt.current_balance)}."
    if debt.current_balance == D0:
        msg += " Paid off. Well done!"
    elif ticked:
        msg += " This month's checklist is ticked too."
    return {"reply": msg + ' Wrong? Say "undo".', "intent": "log_payment",
            "actions": [{"tool": "update_debt", "input": {"name": debt.name}, "message": msg}]}


def _undo_payment(user, log):
    """Take back a card payment recorded in chat: the balance goes back up by what
    was paid, and this month's checklist line is unticked again."""
    from activity.context import activity_context, log_activity
    from financial_planner.models import ChecklistItem, Debt
    from financial_planner.services import recalculate_avalanche_order, sync_current_month
    d = log.details or {}
    debt = Debt.objects.filter(user=user, pk=log.object_id).first()
    if debt is None:
        return {"reply": "That card or loan isn't in your Planner any more, so there's nothing to undo.", "intent": "undo"}
    amount = Decimal(d.get("amount") or 0)
    with activity_context(source="assistant", reason="Undid a payment made in Aurora chat"):
        if d.get("item"):
            item = ChecklistItem.objects.filter(pk=d["item"], monthly_plan__user=user, is_completed=True).first()
            if item:
                item.is_completed, item.completed_at, item.paid_amount, item.balance_adjusted = False, None, None, True
                item.save()
        debt.current_balance += amount
        if not debt.is_active and debt.current_balance > 0:
            debt.is_active, debt.paid_off_date = True, None
        debt.save()
        log.action = "chat_undone"                 # can't be undone twice
        log.save(update_fields=["action"])
        recalculate_avalanche_order(user)
        sync_current_month(user)
    msg = f"Took back the {money(amount)} payment on {debt.name}. Balance is {money(debt.current_balance)} again."
    if d.get("item"):
        msg += " This month's checklist line is unticked."
    return {"reply": msg, "intent": "undo",
            "actions": [{"tool": "update_debt", "input": {"name": debt.name}, "message": msg}]}


def log_entry(user, text, today):
    """A reply when `text` is something to record, else None."""
    t = " ".join(str(text).strip().rstrip(".!").split())
    low = t.lower()

    if re.fullmatch(r"(undo|remove|delete)( that| it| the last one| the payment| that payment)?", low):
        from activity.context import activity_context
        from activity.models import ActivityLog
        from expenses.models import Expense
        hour_ago = timezone.now() - timedelta(hours=1)
        last = Expense.objects.filter(user=user, notes=CHAT_NOTE, created_at__gte=hour_ago).order_by("-created_at").first()
        paid = ActivityLog.objects.filter(user=user, area="debt", action="chat_paid",
                                          created_at__gte=hour_ago).order_by("-created_at").first()
        if paid and (not last or paid.created_at > last.created_at):
            return _undo_payment(user, paid)
        if not last:
            return {"reply": "There's nothing added in this chat in the last hour to undo. "
                             "Older changes are made on the Expenses page or in Planner → Debts.", "intent": "undo"}
        with activity_context(source="assistant"):
            last.delete()
        msg = f"Removed {last.title} ({money(last.amount)})."
        return {"reply": msg, "intent": "undo",
                "actions": [{"tool": "delete_expense", "input": {"title": last.title}, "message": msg}]}

    # "july 29", "dec 3rd": a date, never an expense.
    if re.fullmatch(rf"(?:on\s+)?{_MONTH}\.?\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,?\s*\d{{4}})?|\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH}", low):
        return None

    # "paid $300 on/to/towards RBC 7K": the card, when it names one; otherwise an expense.
    m = re.fullmatch(rf"(?:i\s+)?(?:just\s+)?(?:paid|pay|payed|made a payment of)\s+{AMT}\s+(?:on|to|towards|toward|for|into|at)\s+(.+?){WHEN}", low)
    if m:
        amount, thing = _amount(m.group(1), m.group(2)), m.group(3)
        debts = _debts_matching(user, thing)
        if len(debts) == 1:
            return _pay_debt(user, debts[0], amount, today)
        if len(debts) > 1:
            names = ", ".join(d.name for d in debts)
            return {"reply": f'Which one: {names}? Say e.g. "paid {money(amount)} on {debts[0].name}".', "intent": "log_payment"}
        return _add_expense(user, _title(t[m.start(3):m.end(3)]), amount, _day(m.group(4), today), today)

    # "spent $20 on gas", "spent 12 at Tim Hortons yesterday"
    m = re.fullmatch(rf"(?:i\s+)?(?:just\s+)?(?:spent|spend)\s+{AMT}\s+(?:on|for|at)\s+(.+?){WHEN}", low)
    if m:
        return _add_expense(user, _title(t[m.start(3):m.end(3)]), _amount(m.group(1), m.group(2)), _day(m.group(4), today), today)

    # "bought lunch for $15", "had coffee for 4.50 today"
    m = re.fullmatch(rf"(?:i\s+)?(?:just\s+)?(?:bought|had|got|grabbed|paid for)\s+(.+?)\s+for\s+{AMT}{WHEN}", low)
    if m:
        return _add_expense(user, _title(t[m.start(1):m.end(1)]), _amount(m.group(2), m.group(3)), _day(m.group(4), today), today)

    # "$20 on gas", "15 for laundry"
    m = re.fullmatch(rf"{AMT}\s+(?:on|for|at)\s+(.+?){WHEN}", low)
    if m and not QUESTION.search(low):
        return _add_expense(user, _title(t[m.start(3):m.end(3)]), _amount(m.group(1), m.group(2)), _day(m.group(4), today), today)

    # "coffee 4.50", "smoke $19.28 yesterday": one to three words, then the amount
    m = re.fullmatch(rf"([a-z][a-z0-9'&\- ]{{0,40}}?)\s+{AMT}{WHEN}", low)
    if m and len(m.group(1).split()) <= 3 and not QUESTION.search(m.group(1)):
        amount = _amount(m.group(2), m.group(3))
        debts = _debts_matching(user, m.group(1))
        if debts:
            name = debts[0].name if len(debts) == 1 else m.group(1).upper()
            return {"reply": f'Did you pay {money(amount)} on {name}? Say "paid {money(amount)} on {name}" and I\'ll record it.',
                    "intent": "log_payment"}
        return _add_expense(user, _title(t[m.start(1):m.end(1)]), amount, _day(m.group(4), today), today)
    return None


# ── the answers ──

def debt_free(user, q, today):
    from financial_planner.outlook import build_outlook
    o = build_outlook(user, today=today)
    if not o["has_debts"]:
        return "You have no active debts in your Planner. You're debt-free!"
    s = o["scenarios"]["planner"]
    if not s["months"]:
        return (f"At your Planner's numbers, your debts don't get paid off: there isn't enough left after bills "
                f"to cover the minimums and interest on {money(o['total_debt'])}. Analytics → Your plan shows what it would take.")
    when = date.fromisoformat(s["date"])
    y, m = divmod(s["months"], 12)
    span = " ".join(p for p in (f"{y} year{'s' * (y != 1)}" if y else "", f"{m} month{'s' * (m != 1)}" if m else "") if p)
    text = (f"By your Planner, you're debt-free by {when:%B %Y}: {span} from now, paying {money(s['budget'])} a month "
            f"toward {money(o['total_debt'])} of debt, with about {money(s['interest'])} more in interest.")
    if o.get("double"):
        text += (" That's your double minimums plan: the payment is next month's and changes as debts finish"
                 + (f", with what's left over going to {o['double']['leftover_to']}." if o["double"]["leftover_to"] else "."))
    from .debt_plan import realistic
    r = realistic(user, today, o)
    if r:
        if r["spare"] < 0:
            how = (f"at your actual spending you're about {money(-r['spare'])} a month short, so only the minimums get paid, "
                   f"and money freed up when a debt ends goes to your budget and savings, not other debts")
        else:
            how = (f"at your actual spending about {money(r['spare'])} a month is left for extra, and money freed up when "
                   f"a debt ends goes to your budget and savings, not other debts")
        text += (f"\n\nRealistically: {r['date']:%B %Y}" if r["date"] else "\n\nRealistically: not within 40 years") + f" ({how})."
        if not r["date"] or r["date"] > when:
            text += (" Closing the gap and keeping new card spending flat moves you toward the Planner's date."
                     if r["spare"] < 0 else " Keeping new card spending flat moves you toward the Planner's date.")
        elif r["date"] < when:
            text += " That's sooner than the Planner, if that spare money really goes to your debts."
    return text


def due(user, q, today):
    from financial_planner.reminders import build_reminders
    n = re.search(r"(?:next|coming)\s+(\d{1,2})\s+days?", q)
    days = (min(int(n.group(1)), 60) if n else 14 if re.search(r"(two|2)\s+weeks|fortnight", q)
            else 30 if "month" in q else 7)
    r = build_reminders(user, today=today, days=days)
    if not r["due"]:
        return f"Nothing is due in the next {days} days, going by your Recurring payments and debts."
    lines = [f"• {d['label']}: {money(d['amount'])}, "
             f"{'today' if d['days'] == 0 else 'tomorrow' if d['days'] == 1 else date.fromisoformat(d['date']).strftime('%a %b ') + str(int(d['date'][8:]))}"
             + (" (automatic)" if d["auto"] else "") for d in r["due"]]
    total = sum((Decimal(d["amount"]) for d in r["due"]), D0)
    return f"Due in the next {days} days ({money(total)} in total):\n" + "\n".join(lines)


def spending(user, q, today):
    from .advisor import _month_figures
    from .insights import THEMES, search_transactions
    ym, label = _month(q, today)
    theme = next((t for t in THEMES if re.search(rf"\b{re.escape(t.split(' ')[0])}", q)), None)
    if theme:
        y, m = (int(x) for x in ym.split("-"))
        from calendar import monthrange
        r = search_transactions(user, theme=theme, date_from=f"{ym}-01", date_to=f"{ym}-{monthrange(y, m)[1]}", limit=1)
        if not r.get("count"):
            return f"I didn't find any {theme} spending {label}."
        top = (r.get("by_merchant") or [{}])[0]
        cards = r.get("by_account") or []
        return (f"You spent {money(r.get('net') or r.get('total_spent'))} on {theme} {label}, over {r['count']} purchase"
                f"{'s' * (r['count'] != 1)}" + (f". Most of it at {top['merchant']} ({money(top['total'])})" if top.get("merchant") else "")
                + (". By account: " + ", ".join(f"{a['account']} {money(a['total'])}" for a in cards[:4]) if cards else "") + ".")
    f = _month_figures(user, ym)
    if not f["spent"] and not f["income"]:
        return f"I don't have any transactions {label} yet. Upload that month's statements first."
    top = sorted(f["categories"].items(), key=lambda kv: -kv[1])[:3]
    parts = ", ".join(f"{name} {money(v)}" for name, v in top)
    return (f"You spent {money(f['spent'])} {label}" + (f" against {money(f['income'])} of income" if f["income"] else "")
            + _partial(user, ym, today) + (f". Biggest: {parts}." if parts else "."))


def income(user, q, today):
    from .advisor import _month_figures
    ym, label = _month(q, today)
    f = _month_figures(user, ym)
    return f"Your income {label} was {money(f['income'])}{_partial(user, ym, today)}" + (
        f", and you spent {money(f['spent'])}." if f["spent"] else ".")


def left_to_spend(user, q, today):
    from .advisor import _month_figures
    from financial_planner.outlook import build_outlook
    o = build_outlook(user, today=today)
    b = o["basis"]
    planned = Decimal(str(b["planner_pay"])) - Decimal(str(b["planner_bills"])) - Decimal(str(b["planner_savings"])) \
        - Decimal(str(o["debts_need"]))
    f = _month_figures(user, f"{today:%Y-%m}")
    return (f"Your Planner leaves {money(planned)} a month after bills, savings and debt minimums. "
            f"So far this month you've spent {money(f['spent'])} on everything (bills included) "
            f"against {money(f['income'])} of income received{_partial(user, f'{today:%Y-%m}', today)}. Anything left over is best put on your highest-rate debt.")


def extra(user, q, today):
    from financial_planner.outlook import build_outlook
    from financial_planner.usage_plan import card_status, get_strategy
    if get_strategy(user) == "usage":
        # On the card plan the extra goes where the Planner's card payments put it.
        cs = card_status(user, today)
        rows = [p for p in cs.get("planner_payments") or [] if Decimal(str(p["left"])) > 0]
        target = cs.get("this_month_target")
        head = f"You're on the card plan (cards under {target}% this month)" if target else "You're on the card plan"
        if not rows:
            return head + ". This month's card payments in the Planner are all paid. Nice!"
        return (head + ". Still to pay this month: " + ", ".join(
            f"{p['name']} {money(p['left'])}" for p in rows)
            + ". The Planner splits it so the fullest cards come down first.")
    o = build_outlook(user, today=today)
    if not o["has_debts"]:
        return "You have no debts to pay extra on."
    s = o["scenarios"]["planner"]
    rows = sorted(((d["name"], v["extra"]) for d in o["debts"] for k, v in s["debts"].items()
                   if str(d["id"]) == k and v["extra"] >= 1), key=lambda r: -r[1])
    if o.get("double"):
        # On double minimums the leftover goes to the debt they picked, not the highest rate.
        to = o["double"]["leftover_to"]
        if rows:
            return ("You're on double minimums: every card pays twice its minimum, and next month's extra goes to "
                    + ", then ".join(f"{n} ({money(v)})" for n, v in rows) + ".")
        return ("You're on double minimums. Next month's plan has nothing left over after the cards' double payments"
                + (f"; when there is, it goes to {to}." if to else "."))
    if not rows:
        top = max(o["debts"], key=lambda d: d["rate"])
        return (f"Your Planner has nothing extra after the minimums right now. When you do, put it on {top['name']} "
                f"({top['rate']}%), your highest rate.")
    return ("Put the extra on " + ", then ".join(f"{n} ({money(v)})" for n, v in rows)
            + ". Highest rate first saves the most interest.")


def recurring(user, q, today):
    """Planned recurring payments and income, a month's worth (every 2 weeks = 26 a year)."""
    from financial_planner.models import Debt, RecurringItem
    per_month = {"monthly": Decimal(1), "varies": Decimal(1), "biweekly": Decimal(26) / 12, "weekly": Decimal(52) / 12,
                 "quarterly": Decimal(1) / 3, "halfyear": Decimal(1) / 6, "yearly": Decimal(1) / 12}
    items = list(RecurringItem.objects.filter(user=user, is_active=True))
    if not items:
        return "You haven't added any recurring payments yet. Add them in Planner → Recurring."

    def line(i):
        m = i.amount * per_month.get(i.frequency, Decimal(1))
        when = (f"every 2 weeks, ≈ {money(m)}/month" if i.frequency == "biweekly"
                else f"weekly, ≈ {money(m)}/month" if i.frequency == "weekly"
                else f"{i.get_frequency_display().lower()} from {i.anchor_date:%b} {i.anchor_date.day}, ≈ {money(m)}/month"
                if i.frequency in RecurringItem.MONTH_STEP and i.anchor_date
                else f"day {i.due_day}" if i.due_day else "no due day")
        return m, f"• {i.label}: {money(i.amount)} ({when})" + (" · by card" if i.paid_by_card else "")

    out_rows = sorted((line(i) + (i.due_day or 99,) for i in items if i.category != "income"), key=lambda r: r[2])
    in_rows = [line(i) for i in items if i.category == "income"]
    spend = sum((r[0] for r in out_rows), D0)
    income = sum((r[0] for r in in_rows), D0)
    minimums = sum((d.minimum_payment or D0 for d in Debt.objects.filter(user=user, is_active=True)), D0)
    text = f"Planned payments come to {money(spend)} a month ({len(out_rows)} items):\n" + "\n".join(r[1] for r in out_rows)
    if minimums:
        text += f"\n\nPlus {money(minimums)} a month in debt minimums."
    if in_rows:
        text += f"\n\nPlanned income: {money(income)} a month:\n" + "\n".join(r[1] for r in in_rows)
        text += f"\n\nThat leaves {money(income - spend - minimums)} a month after payments and minimums."
    return text + "\n\n(Every-2-weeks items are counted as 26 a year.)"


def goals(user, q, today):
    from financial_planner.models import SavingsGoal
    gs = list(SavingsGoal.objects.filter(user=user))
    fund_line = emergency_fund(user, q, today, short=True)
    if not gs:
        return (fund_line + "\n\n" if fund_line else "") + "You don't have any other savings goals. Add one in Planner → Savings."
    lines = [fund_line] if fund_line else []
    for g in gs:
        pct = min(g.saved / g.target * 100, 100) if g.target else 0
        lines.append(f"• {g.name}: {money(g.saved)} of {money(g.target)} ({pct:.0f}%)"
                     + (f", by {g.target_date:%b %Y}" if g.target_date else ""))
    return "Your savings:\n" + "\n".join(lines)


def net_worth(user, q, today):
    from expenses.account_views import bank_balances
    from financial_planner.models import Debt, Investment
    from financial_planner.investments import summarize
    banks = sum((b for _, b, _ in bank_balances(user, today) if b is not None), D0)
    debts = sum((d.current_balance for d in Debt.objects.filter(user=user, is_active=True)), D0)
    inv = {}
    for i in Investment.objects.filter(user=user, is_active=True).prefetch_related("payments"):
        inv[i.currency] = inv.get(i.currency, D0) + Decimal(str(summarize(i)["worth"] or 0))
    from financial_planner.fx import current_rates
    from financial_planner.investments import _to_cad
    rates = current_rates(user) if any(c != "CAD" for c in inv) else {}
    invest_cad, missing = D0, []
    for c, v in inv.items():
        conv = _to_cad(v, c, rates)
        if conv is None:
            missing.append(f"{c} {v:,.0f}")
        else:
            invest_cad += conv
    total = banks + invest_cad - debts
    return (f"Your net worth is about {money(total)}: bank balances {money(banks)} plus investments "
            f"{money(invest_cad)} (in CAD at today's rates), minus debts {money(debts)}."
            + (f" Not counted (no exchange rate yet): {', '.join(missing)}." if missing else ""))


def interest(user, q, today):
    from .advisor import _month_figures
    from financial_planner.models import Debt
    debts = list(Debt.objects.filter(user=user, is_active=True, current_balance__gt=0))
    monthly = sum((d.current_balance * d.annual_interest_rate / 1200 for d in debts), D0)
    last = (today.replace(day=1) - timedelta(days=1))
    f = _month_figures(user, f"{last:%Y-%m}")
    charged = f["interest"] + f["fees"]
    return (f"At today's balances your debts cost about {money(monthly)} a month in interest."
            + (f" Your statements show {money(charged)} of interest and fees charged in {last:%B}." if charged else ""))


def limits(user, q, today):
    from .advisor import budget_status
    bs = budget_status(user, month=f"{today:%Y-%m}")["budgets"]
    if not bs:
        return "You haven't set any spending limits. Add them in Planner → Limits."
    return "Your limits this month:\n" + "\n".join(
        f"• {b['label']}: {money(b['spent'])} of {money(b['limit'])} ({b['percent_used']:.0f}%)" for b in bs)


def credit_score(user, q, today):
    from financial_planner.statement_close import DEFAULT_TARGET, closing_soon
    from financial_planner.models import Debt
    cards = Debt.objects.filter(user=user, is_active=True, credit_limit__gt=0)
    if not cards:
        return "Add your card limits in Planner → Debts and I can show how much of them you're using."
    used = sum((c.current_balance for c in cards), D0)
    limit = sum((c.credit_limit for c in cards), D0)
    soon = closing_soon(user, today, days=31, target=DEFAULT_TARGET)
    tip = ("\n" + "\n".join(f"• {c['label']}: pay {money(c['to_target'])} by {date.fromisoformat(c['pay_by']):%b %d}"
                            for c in soon[:3])) if soon else ""
    return (f"You're using {used / limit * 100:.0f}% of your card limits ({money(used)} of {money(limit)}). "
            f"Under {DEFAULT_TARGET}% usually helps your score. What counts is the balance on each statement date"
            + (", so these help most:" if soon else ".") + tip)


def emergency_fund(user, q, today, short=False):
    """The fund, and the date it's full going by the plan's real deposit dates
    (financial_planner.investments.fund_forecast)."""
    from financial_planner.investments import emergency_fund as fund_of, fund_forecast
    fund, linked = fund_of(user, today)
    if fund is None:
        return "" if short else "You haven't set up an emergency fund. Add a target in Planner → Emergency fund."
    pct = fund.current_balance / fund.target_amount * 100 if fund.target_amount else 0
    head = f"Emergency fund: {money(fund.current_balance)} of {money(fund.target_amount)} ({pct:.0f}%)"
    if fund.is_funded:
        return f"• {head}. It's full!" if short else f"{head}. It's full. Well done!"
    f = fund_forecast(user, today)
    when = ""
    if f:
        d = date.fromisoformat(f["date"])
        when = f", full around {d:%b} {d.day}, {d.year}"
    if short:
        return f"• {head}{when}"
    parts = [head + (when + "." if f else ".")]
    if linked:
        parts.append("Made up of " + ", ".join(l["name"] for l in linked) + ".")
    if f:
        parts.append(f"That's {f['deposits']} deposits on their real dates"
                     + (f", including {money(f['bonus'])} from bonus paycheques" if Decimal(f["bonus"]) else "")
                     + ". Growth and interest aren't counted.")
    elif fund.monthly_contribution:
        parts.append(f"About {money(fund.monthly_contribution)} a month goes in.")
    else:
        parts.append("Nothing is set to go into it yet.")
    return " ".join(parts)


def invest_room(user, q, today):
    from financial_planner.invest_room import build_invest_room
    r = build_invest_room(user, today)
    safe = Decimal(str(r["safe_monthly"]))
    text = (f"About {money(safe)} a month is free to invest after your plan" if safe > 0
            else "Nothing is free to invest after your plan right now")
    text += f" (the lower of your Planner, {money(r['by_plan']['left'])} left"
    if r.get("by_statements"):
        text += f", and your statements, {money(r['by_statements']['left'])} left"
    text += ")."
    if r.get("bonus_paycheque"):
        text += f" Next month's extra paycheque ({money(r['bonus_paycheque'])}) isn't counted; it's a bonus."
    first = {"fund": "fill the emergency fund", "debts": "pay down high-rate debt"}
    if r.get("weigh_first"):
        text += " Worth weighing first: " + " and ".join(first.get(w, w) for w in r["weigh_first"]) + "."
    return text + " General information only, not investment advice."


def owed(user, q, today):
    from financial_planner.models import Debt
    debts = sorted(Debt.objects.filter(user=user, is_active=True, current_balance__gt=0),
                   key=lambda d: -d.current_balance)
    if not debts:
        return "You don't owe anything in your Planner. Debt-free!"
    total = sum((d.current_balance for d in debts), D0)
    cards = [d for d in debts if d.debt_type == "credit_card"]
    lines = [f"• {d.name}: {money(d.current_balance)}" + (f" at {d.annual_interest_rate.normalize()}%" if d.annual_interest_rate else "")
             for d in debts]
    text = f"You owe {money(total)} across {len(debts)} debt{'s' * (len(debts) != 1)}"
    if cards and len(cards) != len(debts):
        text += f" ({money(sum((d.current_balance for d in cards), D0))} on cards)"
    return text + ":\n" + "\n".join(lines)


def _period(q, today):
    """(from, to, label) for "today", "this week" (from Monday), "this month",
    "last month", "last week"; this week when none is named."""
    if "today" in q:
        return today, today, "today"
    if "last week" in q:
        start = today - timedelta(days=today.weekday() + 7)
        return start, start + timedelta(days=6), "last week"
    if "last month" in q:
        end = today.replace(day=1) - timedelta(days=1)
        return end.replace(day=1), end, f"in {end:%B}"
    if "month" in q:
        return today.replace(day=1), today, "this month"
    return today - timedelta(days=today.weekday()), today, "this week"


def biggest(user, q, today):
    from .insights import search_transactions
    start, end, label = _period(q, today)
    r = search_transactions(user, date_from=start.isoformat(), date_to=end.isoformat(), limit=100)
    rows = [t for t in r.get("transactions") or [] if Decimal(t["amount"]) < 0]
    if not rows:
        return f"I don't see any spending {label} yet (from your statements and what you've added)."
    rows.sort(key=lambda t: Decimal(t["amount"]))
    top = rows[0]
    d = date.fromisoformat(top["date"])
    text = (f"Your biggest expense {label} was {top['title']}: {money(-Decimal(top['amount']))} on {d:%a %b} {d.day}"
            + (f" ({top['account']})" if top.get("account") else "") + ".")
    if len(rows) > 1:
        text += " Next: " + ", ".join(f"{t['title']} {money(-Decimal(t['amount']))}" for t in rows[1:3]) + "."
    return text


COMPARE = re.compile(r"(this month).*(last month)|(last month).*(this month)|(vs|versus|than|compared? (to|with)) last month")


def compare_months(user, q, today):
    """This month so far against last month, and against last month to the same day."""
    from .advisor import _month_figures
    this_ym = f"{today:%Y-%m}"
    last_end = today.replace(day=1) - timedelta(days=1)
    last_ym = f"{last_end:%Y-%m}"
    now, before = _month_figures(user, this_ym), _month_figures(user, last_ym)
    if not before["spent"] and not now["spent"]:
        return "I don't have statements for this month or last month yet."
    text = (f"This month so far you've spent {money(now['spent'])}; last month ({last_end:%B}) you spent "
            f"{money(before['spent'])} in all{_partial(user, this_ym, today)}.")
    # Same point last month: day 1 to today's day.
    same_day = last_end.replace(day=min(today.day, last_end.day))
    then = _month_figures(user, last_ym, until=same_day)["spent"]
    if then:
        diff = now["spent"] - then
        text += (f" By the {same_day.day}{'th' if 10 <= same_day.day % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(same_day.day % 10, 'th')}"
                 f" of last month you'd spent about {money(then)}, so you're {money(abs(diff))} "
                 f"{'ahead of' if diff > 0 else 'behind'} that pace.")
    cats = sorted(((c, v - before["categories"].get(c, D0)) for c, v in now["categories"].items()), key=lambda kv: -kv[1])
    ups = [f"{c} +{money(v)}" for c, v in cats[:2] if v > 0]
    if ups:
        text += " Up most against last month's total: " + ", ".join(ups) + "."
    return text


CHART_WORDS = re.compile(r"\b(chart|graph|plot|visuali[sz]e|visual)\b")
CHART_KINDS = [
    (r"categor", "spending_by_category"),
    (r"usage|utili[sz]", "card_usage"),
    (r"emergency", "emergency_fund"),
    (r"net ?worth|\bworth\b", "net_worth"),
    (r"cash ?flow|bank|balance|paycheque|payday", "cash_flow"),
    (r"pay ?off|debt[- ]?free|paying (it )?off|over time", "debt_payoff"),
    (r"\bdebts?\b|\bowe|loans?|cards?", "debts"),
    (r"spen[dt]|spending|expenses?|income|month", "spending_by_month"),
]


def chart(user, q, today):
    """ "Show me a chart of my spending" and the like: the chart, and a line about it."""
    from .charts import KINDS, build_chart
    kind = next((k for pattern, k in CHART_KINDS if re.search(pattern, q)), None)
    if kind is None:
        return {"reply": "I can draw these: " + "; ".join(v.lower() for v in KINDS.values())
                         + '. Say e.g. "chart my spending by category".', "intent": "chart"}
    params = {"month": _month(q, today)[0]} if kind == "spending_by_category" else {}
    c = build_chart(user, kind, today=today, **params)
    if c is None:
        return {"reply": "There isn't enough data for that chart yet.", "intent": "chart"}
    return {"reply": "Here it is. Tap the chart for exact amounts, or Table for the numbers.", "intent": "chart", "charts": [c]}


# A chart that goes with a quick answer: (kind, params) from the question.
ANSWER_CHARTS = {
    "spending": lambda q, today: ("spending_by_category", {"month": _month(q, today)[0]}),
    "compare_months": lambda q, today: ("spending_by_month", {}),
    "owed": lambda q, today: ("debts", {}),
    "debt_free": lambda q, today: ("debt_payoff", {}),
    "emergency_fund": lambda q, today: ("emergency_fund", {}),
    "net_worth": lambda q, today: ("net_worth", {}),
}


def _with_chart(user, out, q, today):
    from .charts import build_chart
    pick = ANSWER_CHARTS.get(out["intent"])
    if pick is None:
        return out
    if out["intent"] == "spending":
        from .insights import THEMES
        if any(re.search(rf"\b{re.escape(t.split(' ')[0])}", q) for t in THEMES):
            return out                       # "spent on coffee": the category chart isn't about that
    kind, params = pick(q, today)
    c = build_chart(user, kind, today=today, **params)
    return {**out, "charts": [c]} if c else out


TRIP = re.compile(r"\b(vacation|vacay|holiday|trip|travel|travell?ing|visit|visiting)\b")
TRIP_PLAN = re.compile(r"\b(plan|planning|budget|cost|afford)\b")
TRIP_FOLLOW = re.compile(
    r"\b(tickets?|fares?|flights?|air ?fare)\b.*\d"
    r"|\d\s*(k\b)?\s*(inr|rupees|rs|usd|cad|aed|eur|gbp)?\s*(a|per|/|each)\s*day"
    r"|\b(\d|two|three|four|five|six)\s*(people|persons|adults|travell?ers|of us)\b"
    r"|\b(leave|leaving|return|returning|come back|coming back|instead)\b.*\d"
    r"|\bfor\s+(\d+|a|one|two|three|four)\s*(days?|weeks?)\b|\bhow (many days|long)\b"
    r"|\b(not paid|unpaid|no pay|without pay|paid leave|paid vacation)\b"
    r"|\b(leave out|leave off|exclude|excluding|without|skip|remove|ignore|not counting|don'?t (count|include|add)|do not (count|include|add))\b")


HOW_LONG = re.compile(r"\b(how many days|how long|how much time|how many weeks)\b")


PAY_STATEMENT = re.compile(r"\b(vacations?|time off|holidays?|leave|trips?)\b")
TRIP_QUESTIONS = ("Which dates? For example", "Where are you going, and when?")


def _just_dates(trip, text, today):
    """A message that only gives dates ("july 29", "aug 3 to sep 1"): an answer to "Which dates?"."""
    said = {k for k, v in trip.parse_request(text, today).items() if v is not None and k != "ticket_total"}
    return bool(said) and said <= {"start", "end"} and len(text) <= 40


def _asked_about_trip(history):
    """Aurora's last reply asked for the trip's dates or destination."""
    last = next((m for m in reversed(history or []) if isinstance(m, dict) and m.get("role") == "assistant"), None)
    return bool(last and any(x in str(last.get("content") or "") for x in TRIP_QUESTIONS))


def _is_trip_plan(q):
    from financial_planner.vacation import find_destination
    return bool((TRIP.search(q) or (HOW_LONG.search(q) and find_destination(q)))
                and (TRIP_PLAN.search(q) or find_destination(q)))


def vacation(user, q, history, today):
    """ "Plan my vacation to India Mar 3 to Mar 24", and follow-ups to it ("ticket is
    $1450", "budget ₹2000 a day", "2 people", "leave Mar 5 instead")."""
    from financial_planner import vacation as trip
    asked = [" ".join(str(m.get("content") or "").lower().split()) for m in (history or [])
             if isinstance(m, dict) and m.get("role") == "user" and isinstance(m.get("content"), str)][-8:]
    first = next((i for i in range(len(asked) - 1, -1, -1)
                  if _is_trip_plan(asked[i]) and trip.parse_request(asked[i], today)["destination"]), None)
    said = {k: v for k, v in trip.parse_request(q, today).items() if v is not None and k != "ticket_total"}
    # "my vacation is not paid": kept for every trip from now on.
    pay_note = PAY_STATEMENT.search(q) and said.get("unpaid") is not None
    if pay_note:
        trip.remember_pay(user, said["unpaid"])
        if first is None and not (said.keys() - {"unpaid"}):
            return {"reply": ("Noted: I'll plan your trips with unpaid time off, so the paycheques that pay for "
                              "your days away are cut. Say \"my vacation is paid\" to change it." if said["unpaid"] else
                              "Noted: I'll plan your trips with paid time off. Say \"my vacation is not paid\" to change it."),
                    "intent": "vacation"}
    if _is_trip_plan(q) and (said.get("destination") or said.get("start")):
        pieces = [q]                                       # a new trip
    elif first is not None and said and (TRIP_FOLLOW.search(q) or _asked_about_trip(history)):
        if any(not (TRIP_FOLLOW.search(a) or _just_dates(trip, a, today)) for a in asked[first + 1:]):
            return None                                    # the AI may have changed the plan since: it redoes it
        pieces = [asked[first]] + [a for a in asked[first + 1:] if TRIP_FOLLOW.search(a) or _just_dates(trip, a, today)] + [q]
    elif _is_trip_plan(q) and first is None and not said:
        pieces = [q]                                       # "plan my vacation": ask where and when
    else:
        return None                                        # anything else about a trip: the AI
    want = trip.merge(pieces, today)
    if not want.get("destination"):
        return {"reply": 'Where are you going, and when? For example: "plan my vacation to India Mar 3 to Mar 24".',
                "intent": "vacation"}
    if not want.get("start"):
        return {"reply": 'Which dates? For example: "Mar 3 to Mar 24", or "Mar 3 for 3 weeks".', "intent": "vacation"}
    people = want.get("travellers") or 1
    ticket = want.get("ticket")
    if ticket and want.get("ticket_total"):
        ticket = ticket / people
    p = trip.plan(user, want["destination"], want["start"], want.get("end"), travellers=people, ticket=ticket,
                  daily=want.get("daily"), daily_currency=want.get("daily_currency"), today=today,
                  skip=want.get("skip"),
                  unpaid=bool(want["unpaid"] if want.get("unpaid") is not None else trip.unpaid_default(user)))
    if not p["ok"]:
        return {"reply": p["message"], "intent": "vacation"}
    return {"reply": trip.summary(p), "intent": "vacation", "charts": [trip.chart(p)]}


def help_text(user, q, today):
    return ("I can answer these straight away:\n" + "\n".join(f"• {s}" for s in SUGGESTIONS)
            + '\n\nAnd log things for you: "spent $20 on gas", "coffee 4.50", "paid $300 on RBC". '
              'Say "undo" to take back the last expense or card payment.\n\n'
              'Plan a trip: "plan my vacation to India Mar 3 to Mar 24" (then "ticket is $1,450", "budget ₹2000 a day").\n\n'
              'And draw charts: "chart my spending by month", "graph my card usage", "chart my debt payoff".')


# First match wins, so the more specific questions come first.
INTENTS = [
    (r"emergency", emergency_fund),
    (r"afford to invest|(can|should) i invest|how much (can|could) i invest|free to invest|room to invest", invest_room),
    (r"debt[- ]?free|pay(ing)? (it all |everything )?off|out of debt|when .*(done|free)", debt_free),
    (r"(biggest|largest|most expensive|highest) (expense|purchase|spend|transaction|thing|buy|bill)", biggest),
    (r"how much (do|did) i owe|\bi owe\b|total (debt|owed|i owe)|how much debt|what do i owe", owed),
    (r"credit score|utili[sz]ation|30 ?%|statement date|report", credit_score),
    (r"which (card|debt)|(where|what).*(extra|put|pay first)|pay first|avalanche", extra),
    (r"recurring|planned (payments?|bills?|expenses?|costs?)|(monthly|regular|fixed) (bills|payments|costs|expenses)", recurring),
    (r"\b(due|upcoming|coming up)\b|bills? (this|next)|pay (this|next) (week|month)", due),
    (r"\bgoals?\b|saving(s)? for|\bsaved\b", goals),
    (r"net ?worth|what am i worth|how much do i own", net_worth),
    (r"interest", interest),
    (r"\blimits?\b|\bbudgets?\b", limits),
    (r"left (to spend|this month|over)|can i (still )?spend|safe to spend|how much .*left", left_to_spend),
    (r"\b(income|earn(ed)?|salary|got paid|pay ?cheque)\b", income),
    (r"spen[dt]|spending|expenses?|cost me", spending),
    (r"what can you|help me|^help$|^\?$", help_text),
]


# Quick answers are general. A question about something specific - one of the
# user's own cards or goals, a year or period, a why / what if / comparison -
# gets a better answer from the AI, so it goes there instead.
SPECIFIC = re.compile(
    r"\b(20\d\d|this year|last year|per year|a year|yearly|annual|history|since|compare|compared|vs|versus|why|"
    r"what if|if i|how long|until|instead|difference|trend|each month|every month|breakdown|explain|"
    r"walk me|per month|average|over the|so far this year)\b")
GENERIC_WORDS = {"card", "cards", "credit", "visa", "mastercard", "master", "loan", "loans", "debt", "debts", "line",
                 "account", "accounts", "chequing", "checking", "savings", "saving", "bank", "fund", "goal", "goals",
                 "the", "my", "and", "for", "from", "new", "old", "main", "other", "personal", "monthly", "payment",
                 "payments", "rd", "fd", "insurance", "policy", "trip", "home", "emergency"}


def _own_names(user):
    """Distinctive words from the user's own debts, accounts, goals and investments."""
    from expenses.models import Account
    from financial_planner.models import Debt, Investment, SavingsGoal
    names = [*Debt.objects.filter(user=user).values_list("name", flat=True),
             *Account.objects.filter(user=user).values_list("name", flat=True),
             *SavingsGoal.objects.filter(user=user).values_list("name", flat=True),
             *Investment.objects.filter(user=user).values_list("name", flat=True)]
    words = set()
    for n in names:
        for w in re.findall(r"[a-z][a-z0-9]{2,}", str(n).lower()):
            if w not in GENERIC_WORDS:
                words.add(w)
    return words


def _own_names_in(user, q):
    return any(re.search(rf"\b{re.escape(w)}\b", q) for w in _own_names(user))


def too_specific(user, q):
    if len(q.split()) > 14 or SPECIFIC.search(q):
        return True
    own = _own_names(user)
    return any(re.search(rf"\b{re.escape(w)}\b", q) for w in own)


def answer(user, question, today=None, history=None):
    q = " ".join(str(question or "").lower().split())
    if not q:
        return None
    today = today or timezone.localdate()
    if len(q) <= 300:
        trip = vacation(user, q, history, today)
        if trip:
            return trip
    if len(q) > 140:                     # long questions need real reasoning
        return None
    logged = log_entry(user, question, today)
    if logged:
        return logged
    if CHART_WORDS.search(q) and not _own_names_in(user, q):
        return chart(user, q, today)
    if COMPARE.search(q) and not _own_names_in(user, q):
        return _with_chart(user, {"reply": compare_months(user, q, today), "intent": "compare_months"}, q, today)
    if too_specific(user, q):
        return None
    for pattern, fn in INTENTS:
        if re.search(pattern, q):
            return _with_chart(user, {"reply": fn(user, q, today), "intent": fn.__name__}, q, today)
    return None
