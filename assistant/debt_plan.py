"""
A debt plan in the user's own order, shown as a card under Aurora's reply.

The rules:
  - every debt keeps getting its minimum (cards: interest plus their principal part);
  - from the start month, the extra a month goes to the first debt in the user's
    order that still owes, then the next one, and so on;
  - when a debt is paid off at or after the start month, its payment rolls into the
    plan (snowball). A debt that ends before the start is left alone: that money is
    already part of the user's budget (e.g. moved to savings by the Planner).

Everything comes from the Planner's balances, rates and payments, and the spare money
from the same outlook as Analytics, so the card never shows a made-up number.
"""
from datetime import date

from financial_planner.outlook import _debts

MAX_MONTHS = 480
SENSITIVITY = (50, 100, 200, 300)


def _month(today, i):
    y, m = divmod(today.month - 1 + i, 12)
    return date(today.year + y, m + 1, 1)


def _at(today, i):
    """The month of simulated payment i. The first payment is next month, as in the
    Planner's outlook: this month's payments are already in the balances."""
    return _month(today, i + 1)


def _index(today, ym):
    """A YYYY-MM month as a payment index (0 = next month)."""
    y, m = (int(x) for x in str(ym)[:7].split("-"))
    return max((y - today.year) * 12 + m - today.month - 1, 0)


def _label(d):
    return d.strftime("%b %Y")


def match(debts, name):
    import re

    def tokens(text):
        return re.findall(r"[a-z]+|\d+[a-z]*", str(text).lower())
    ws = tokens(name)
    words = [w for w in ws if w not in ("card", "the", "my", "and", "loan") or len(ws) == 1]
    hits = [d for d in debts if words and all(any(t.startswith(w) for t in tokens(d["name"])) for w in words)]
    return hits[0] if len(hits) == 1 else None


def run(debts, order, start_at, extra, rollover=True, steps=None):
    """Month by month. Returns each debt's payoff month index, interest, total paid,
    and the balance history (per debt) for every month. steps: {index: extra} where
    the extra a month changes (e.g. a deposit ends and its money joins the plan)."""
    steps = steps or {}
    bal = {d["id"]: d["balance"] for d in debts}
    finish, interest, paid, history, events = {}, {d["id"]: 0.0 for d in debts}, {d["id"]: 0.0 for d in debts}, [], []
    rolled = 0.0
    for i in range(MAX_MONTHS):
        if all(b <= 0.005 for b in bal.values()):
            break
        for d in debts:                                   # interest, then the minimum
            b = bal[d["id"]]
            if b <= 0:
                continue
            charge = b * d["rate"] / 12
            interest[d["id"]] += charge
            due = (charge + d["principal"]) if d["follows_interest"] else d["pays"]
            pay = min(b + charge, due)
            bal[d["id"]] = b + charge - pay
            paid[d["id"]] += pay
        if i in steps:
            extra = steps[i]
        if i >= start_at:                                  # the plan's money, in the user's order
            pool = extra + rolled
            for d in order:
                if pool <= 0.005:
                    break
                pay = min(bal[d["id"]], pool)
                if pay > 0:
                    bal[d["id"]] -= pay
                    paid[d["id"]] += pay
                    pool -= pay
        for d in debts:
            if bal[d["id"]] <= 0.005 and d["id"] not in finish:
                bal[d["id"]] = 0.0
                finish[d["id"]] = i
                if rollover and i >= start_at:
                    rolled += d["pays"]
                    events.append({"i": i, "debt": d["name"], "frees": round(d["pays"], 2)})
                elif i < start_at:
                    events.append({"i": i, "debt": d["name"], "frees": 0})
        history.append(dict(bal))
    return {"finish": finish, "interest": interest, "paid": paid, "history": history, "events": events,
            "done": all(b <= 0.005 for b in bal.values())}


def spare_money(user, today):
    """What's left a month after bills, living costs and every minimum (the outlook)."""
    from financial_planner.outlook import build_outlook
    try:
        o = build_outlook(user, today=today)
        return round(o["basis"]["estimated_budget"] - o["debts_need"], 2)
    except Exception:
        return None


def realistic(user, today, outlook=None):
    """The realistic path: every debt gets its own payment, plus only the spare money
    the user really has (from actual spending, none if they're short). A payment that
    ends isn't moved to other debts: the Planner moves that money elsewhere (savings)."""
    from financial_planner.outlook import build_outlook
    o = outlook or build_outlook(user, today=today)
    debts = _debts(user)
    if not debts:
        return None
    spare = round(o["basis"]["estimated_budget"] - o["debts_need"], 2)
    order = sorted(debts, key=lambda d: (d.get("rank", 0), -d["rate"]))
    r = run(debts, order, 0, max(spare, 0.0), rollover=False)
    totals = [round(sum(h.values()), 2) for h in r["history"]]
    months = (max(r["finish"].values()) + 1) if r["done"] and r["finish"] else None
    return {"months": months, "date": _month(today, months) if months else None, "spare": spare,
            "extra": max(spare, 0.0), "interest": round(sum(r["interest"].values()), 2), "totals": totals}


def build(user, first, start=None, extra=None, today=None, steps=None):
    from django.utils import timezone
    today = today or timezone.localdate()
    debts = _debts(user)
    if not debts:
        return {"ok": False, "message": "There are no debts with a balance in the Planner."}
    names = [first] if isinstance(first, str) else list(first or [])
    chosen = []
    for n in names:
        d = match(debts, n)
        if d is None:
            return {"ok": False, "message": f"No single debt matches '{n}'. Debts: " + ", ".join(d["name"] for d in debts) + "."}
        if d not in chosen:
            chosen.append(d)
    if not chosen:
        return {"ok": False, "message": "Which debt should get the extra first?"}
    rest = sorted((d for d in debts if d not in chosen), key=lambda d: (d.get("rank", 0), -d["rate"]))
    order = chosen + rest
    try:
        start_at = _index(today, start) if start else 0
    except (TypeError, ValueError):
        return {"ok": False, "message": "start must be a month like 2027-08."}
    step_at = {}
    for st in steps or []:
        try:
            i, amt = _index(today, st.get("from")), round(max(float(st.get("extra")), 0.0), 2)
        except (TypeError, ValueError, AttributeError):
            return {"ok": False, "message": "Each step needs from (YYYY-MM) and extra (the new extra a month)."}
        step_at[max(i, start_at)] = amt
    spare = spare_money(user, today)
    extra_given = extra not in (None, "")
    try:
        extra = round(max(float(extra), 0.0), 2) if extra_given else max(spare or 0.0, 0.0)
    except (TypeError, ValueError):
        return {"ok": False, "message": "extra must be a number."}

    base = run(debts, order, start_at, 0.0, rollover=False)
    plan = run(debts, order, start_at, extra, rollover=True, steps=step_at)
    target = chosen[0]
    tid = target["id"]

    def when(res, did):
        i = res["finish"].get(did)
        return _label(_at(today, i)) if i is not None else None

    def free_date(res):
        return _label(_at(today, max(res["finish"].values()))) if res["done"] and res["finish"] else None

    base_int, plan_int = sum(base["interest"].values()), sum(plan["interest"].values())
    # Minimums only can run past 40 years (a card whose minimum barely covers interest):
    # then its interest is counted for 40 years only, so the saving is "at least".

    def saved(res):
        return round(base_int - sum(res["interest"].values()), 2) if res["done"] else None
    t_base, t_plan = base["finish"].get(tid), plan["finish"].get(tid)

    # The chart: the first debt's balance, minimums only vs the plan.
    n = max(len(base["history"]), len(plan["history"]))
    last = max([i for i in (t_base, t_plan) if i is not None] or [n - 1])
    last = min(last + 1, n - 1)
    step = max(1, -(-(last + 1) // 60))
    idx = list(range(0, last + 1, step)) + ([last] if last % step else [])
    rows = []
    for i in idx:
        b = base["history"][i] if i < len(base["history"]) else {}
        p = plan["history"][i] if i < len(plan["history"]) else {}
        rows.append({"label": _at(today, i).strftime("%b %y"),
                     "minimum": round(b.get(tid, 0.0), 2), "plan": round(p.get(tid, 0.0), 2)})
    chart = {"type": "line", "title": f"{target['name']} balance", "x": "label", "unit": "$",
             "series": [{"key": "minimum", "name": "Minimums only"}, {"key": "plan", "name": "Your plan"}],
             "data": rows}

    # What each extra amount would do for the first debt (same rules, real figures).
    sensitivity = []
    for amt in sorted(set(SENSITIVITY) | ({round(extra)} if extra and not step_at else set())):
        r = run(debts, order, start_at, float(amt), rollover=True)
        i = r["finish"].get(tid)
        sensitivity.append({"extra": amt, "paid_off": when(r, tid),
                            "months_sooner": (t_base - i) if (t_base is not None and i is not None) else None,
                            "interest_saved": saved(r),
                            "chosen": bool(extra) and not step_at and amt == round(extra)})
    if step_at:                                            # the user's own stepped plan, as its own row
        sensitivity.append({"extra": extra, "steps": True, "paid_off": when(plan, tid),
                            "months_sooner": (t_base - t_plan) if (t_base is not None and t_plan is not None) else None,
                            "interest_saved": saved(plan), "chosen": True})

    table = []
    for d in order:
        table.append({"name": d["name"], "balance": round(d["balance"], 2), "rate_pct": round(d["rate"] * 100, 2),
                      "minimum": round(d["pays"], 2), "is_card": d["is_card"], "first": d in chosen,
                      "minimums_only": when(base, d["id"]), "plan": when(plan, d["id"]),
                      "interest_plan": round(plan["interest"][d["id"]], 2)})

    milestones = []
    for e in plan["events"]:
        if e["frees"]:
            nxt = next((d["name"] for d in order if plan["finish"].get(d["id"], 10 ** 6) > e["i"]), None)
            text = f"{e['debt']} paid off" + (f"; its ${e['frees']:,.2f} a month now goes to {nxt}" if nxt else "")
        else:
            text = f"{e['debt']} paid off (before the plan starts, so that money stays in your budget)"
        milestones.append((e["i"], 1, text))
    for i, amt in sorted(step_at.items()):
        milestones.append((i, 0, f"Extra becomes ${amt:,.2f} a month"))
    if extra:
        text = f"Plan starts: ${extra:,.2f} a month extra goes to {target['name']}"
    else:
        text = f"Plan starts: no spare money yet, so only payments freed up by finished debts go to {target['name']}"
    milestones.append((start_at, 0, text))
    milestones = [{"month": _label(_at(today, i)), "text": t} for i, _, t in sorted(milestones)]

    minimums_now = round(sum(d["pays"] for d in debts), 2)
    out = {
        "ok": True, "kind": "debt_plan",
        "first": [d["name"] for d in chosen], "order": [d["name"] for d in order],
        "starts": _label(_at(today, start_at)), "extra": extra, "extra_was_given": extra_given,
        "steps": [{"from": _label(_at(today, i)), "extra": a} for i, a in sorted(step_at.items())],
        "spare_per_month": spare,
        "total_debt": round(sum(d["balance"] for d in debts), 2),
        "minimums_per_month": minimums_now,
        "target": {"name": target["name"], "balance": round(target["balance"], 2), "rate_pct": round(target["rate"] * 100, 2),
                   "minimum": round(target["pays"], 2),
                   "paid_off_minimums_only": when(base, tid) or "not within 40 years",
                   "paid_off_plan": when(plan, tid) or "not within 40 years",
                   "months_sooner": (t_base - t_plan) if (t_base is not None and t_plan is not None) else None,
                   "interest_minimums_only": round(base["interest"][tid], 2),
                   "interest_plan": round(plan["interest"][tid], 2)},
        "debt_free_minimums_only": free_date(base), "debt_free_plan": free_date(plan),
        "interest_minimums_only": round(base_int, 2), "interest_plan": round(plan_int, 2),
        "interest_saved": saved(plan), "interest_saved_at_least": not base["done"],
        "never_on_minimums": [d["name"] for d in debts if d["id"] not in base["finish"]],
        "debts": table, "milestones": milestones, "sensitivity": sensitivity, "chart": chart,
    }
    needs = []
    if spare is not None and spare < 0:
        needs.append(f"Right now about ${-spare:,.2f} a month is missing after bills, living costs and minimums. "
                     "Closing that gap comes first; every dollar above it can go to the plan.")
    if not extra:
        needs.append("With no extra yet, only payments freed up by finished debts speed it up. "
                     "The table shows what each extra amount a month would do.")
    out["needs"] = needs
    return out


def summary(p):
    t = p["target"]
    s = (f"{t['name']} (${t['balance']:,.2f} at {t['rate_pct']}%) gets the plan's money from {p['starts']}. "
         f"On minimums only it's paid off {t['paid_off_minimums_only']}; with the plan, {t['paid_off_plan']}")
    if t["months_sooner"]:
        s += f" ({t['months_sooner']} months sooner)"
    s += "."
    if p.get("steps"):
        s += " The extra steps up: " + ", ".join(f"${x['extra']:,.2f} from {x['from']}" for x in p["steps"]) + "."
    if p.get("interest_saved"):
        s += (f" Interest saved across all debts: {'at least ' if p.get('interest_saved_at_least') else ''}"
              f"${p['interest_saved']:,.2f}.")
    if p.get("never_on_minimums"):
        s += " On minimums only these are never paid off: " + ", ".join(p["never_on_minimums"]) + "."
    return s
