"""The Dashboard's "Today" block: what the user needs to know about money right now.

Built from the Cash flow page (build_cashflow) and the card usage (card_status), so
the numbers match what the Planner and Aurora say."""
from decimal import Decimal
from .once import reading_facts

D0 = Decimal("0.00")
NEARLY_FULL = 90                     # same as usage_plan.MAXED_OUT


def _money(v):
    return str(Decimal(v).quantize(Decimal("0.01")))


@reading_facts()
def today_money(user, today):
    from .cashflow import build_cashflow, safe_now
    from .usage_plan import card_status

    cf = build_cashflow(user, today=today, days=60)
    periods = cf["periods"]
    safe = safe_now(cf)
    payday = next((p["date"] for p in periods if p["label"] is not None and p["date"] > today.isoformat()), None)
    short = cf["first_short"]

    cards = []
    try:
        for c in card_status(user, today)["cards"]:
            if c.get("usage_percent") is None:
                continue
            cards.append({"name": c["name"], "usage": round(c["usage_percent"]),
                          "nearly_full": c["usage_percent"] >= NEARLY_FULL})
    except Exception:
        cards = []
    cards.sort(key=lambda c: -c["usage"])

    return {
        "today": today.isoformat(),
        "bank_now": _money(cf["start_balance"]),
        "balance_source": cf["balance_source"],
        "safe_to_spend": _money(safe) if safe is not None else None,
        "next_payday": payday,
        "below_zero": ({"date": short["date"], "label": short["label"], "balance": _money(short["balance"])}
                       if short else None),
        "cards": cards,
    }
