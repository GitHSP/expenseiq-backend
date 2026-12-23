# assistant/picture.py
#
# The user's whole situation in one call, for open questions: "what should I
# cut?", "am I doing okay?", "can I afford this?", "help me decide". Built from
# the same code as the pages (each part is another tool's figures, cut down),
# so Aurora can look at everything together the way a person would.

from decimal import Decimal

from financial_planner.models import RecurringItem

from .noticing import PERSONAL, noticed, spending_months

D0 = Decimal("0")
PER_MONTH = {"monthly": Decimal("1"), "varies": Decimal("1"), "biweekly": Decimal("26") / 12,
             "weekly": Decimal("52") / 12, "quarterly": Decimal("1") / 3, "halfyear": Decimal("1") / 6,
             "yearly": Decimal("1") / 12}


def _money(v):
    return str(Decimal(v).quantize(Decimal("0.01")))


def _spending(months):
    if not months:
        return {"note": "No statements uploaded yet, so there's no actual spending to look at."}
    cats = {}
    for _, f in months:
        for c, v in f["where"].items():
            cats[c] = cats.get(c, D0) + v
    n = len(months)
    by_cat = sorted(((c, v / n) for c, v in cats.items()), key=lambda kv: -kv[1])
    return {
        "months": [{"month": ym, "income": _money(f["income"]), "spent": _money(f["spent"]),
                    "left_over": _money(f["income"] - f["spent"]), "interest": _money(f["interest"]),
                    "fees": _money(f["fees"])} for ym, f in months],
        "average_per_month_by_category": [{"category": c, "average": _money(v),
                                           "on_yourself": c in PERSONAL} for c, v in by_cat[:15]],
        "on_yourself_per_month": _money(sum((v for c, v in by_cat if c in PERSONAL), D0)),
        "note": "Actual figures from the uploaded statements. spent/left_over are money leaving the bank (card "
                "payments included, as on the Spending page). By category: the bank's own spending plus what was "
                "bought on the cards, each purchase under its own category (card payments not counted again).",
    }


def _planner(user):
    """The Planner's monthly items by kind, per month. Savings and investment
    deposits are marked protected: never suggested as a cut."""
    from financial_planner.models import Investment
    linked = set(Investment.objects.filter(user=user, recurring_item__isnull=False)
                 .values_list("recurring_item_id", flat=True))
    groups = {"income": [], "bills": [], "debt_payments": [], "savings_protected": []}
    for r in RecurringItem.objects.filter(user=user, is_active=True):
        per = (r.amount * PER_MONTH.get(r.frequency, Decimal("1"))).quantize(Decimal("0.01"))
        row = {"label": r.label, "per_month": str(per), "frequency": r.frequency}
        if r.original_currency:
            row["typed_in"] = f"{r.original_amount} {r.original_currency}"
        if r.category == "income":
            groups["income"].append(row)
        elif r.debt_id:
            groups["debt_payments"].append(row)
        elif r.id in linked or "saving" in r.label.lower():
            groups["savings_protected"].append(row)
        else:
            row["kind"] = r.category
            groups["bills"].append(row)
    totals = {k: _money(sum((Decimal(x["per_month"]) for x in v), D0)) for k, v in groups.items()}
    return {**groups, "totals_per_month": totals,
            "note": "The Planner's own items (plans the user typed), per month. savings_protected are savings, "
                    "RD/insurance/investment deposits: never suggest cutting them."}


def _cards(user):
    from .tools import get_card_status
    s = get_card_status(user)
    nxt = s.get("next_month") or {}
    return {"cards": s.get("cards"), "total_balance": s.get("total_balance"), "total_limit": s.get("total_limit"),
            "usage_percent": s.get("usage_percent"), "strategy": s.get("strategy"),
            "this_month_target": s.get("this_month_target"),
            "this_month_payments": [{"name": p["name"], "planned": p["planned"], "paid": p["paid"], "left": p["left"]}
                                    for p in s.get("planner_payments") or []],
            "this_month_end": s.get("this_month_end"),
            "likely_over_target": (s.get("with_usual_spending") or {}).get("warnings"),
            "next_month": {"month": nxt.get("month"), "payments": nxt.get("payments"), "usage": nxt.get("usage")}}


def _bank(user):
    from .tools import get_bank_balance, get_cash_flow
    b, cf = get_bank_balance(user), get_cash_flow(user)
    return {"total_available": b.get("total_available"), "balance": b.get("total_balance"),
            "lowest_coming_up": cf.get("lowest"), "tightest_point_6_months": cf.get("tightest_point_6_months"),
            "first_below_zero": cf.get("first_below_zero"),
            "safe_to_spend_by_paycheque": [{"payday": p.get("payday"), "safe_to_spend": p.get("safe_to_spend")}
                                           for p in (cf.get("paycheques") or [])[:3]]}


def _savings(user):
    from .tools import get_emergency_fund, get_savings_overview, list_goals
    ov, ef = get_savings_overview(user), get_emergency_fund(user)
    return {"monthly_contributions_protected": ov.get("contributions"),
            "emergency_fund": {"balance": ef.get("balance"), "target": ef.get("target"), "is_full": ef.get("is_full"),
                               "full_by": (ef.get("forecast") or {}).get("date")},
            "goals": [{k: g.get(k) for k in ("name", "target", "saved", "target_date")} for g in list_goals(user)["goals"]]}


def _about(user):
    from .personal import memory_lines
    return memory_lines(user)


def get_whole_picture(user, **kwargs):
    """Everything together: actual spending (last months, by category, what's spent on
    themselves), the Planner's items (savings protected), cards, bank and cash flow,
    savings and goals, what Aurora knows about the user, and what she's noticed."""
    months = []
    try:
        months = spending_months(user)
    except Exception:
        pass
    out = {"ok": True}
    parts = {
        "spending": lambda: _spending(months),
        "planner": lambda: _planner(user),
        "cards": lambda: _cards(user),
        "bank": lambda: _bank(user),
        "savings": lambda: _savings(user),
        "about_the_user": lambda: _about(user),
        "noticed": lambda: noticed(user, months=months),
    }
    for name, fn in parts.items():
        try:
            out[name] = fn()
        except Exception:
            out[name] = {"ok": False, "message": "Couldn't load this part."}
    out["how_to_use"] = ("Look at all of it before advising. Savings and deposits are protected. For a change the "
                         "user is weighing, run get_cash_flow with what_if (and get_debt_outlook for payoff) so the "
                         "effect is worked out, not guessed.")
    return out
