"""
Suggested categories for Review's "Needs a decision" list, so most merchants take
one tap (or one "Accept all").

  1. history  the category the user already gives this merchant elsewhere
  2. rules    the statement import's keyword rules (EXPENSE_RULES)
  3. ai       only when asked (a button), one call for the names nothing above
              knows; kept for a week so reloading doesn't ask again.
A suggestion is never applied on its own: the user accepts it.
"""
import json
import logging
import re

from django.core.cache import cache

from .categories import usable

log = logging.getLogger(__name__)
AI_MAX = 60
AI_DAYS = 7
UNSORTED = {"", "Other", "Uncategorized", "Uncategorised"}


def _cache_key(user):
    return f"review-ai:{user.id}"


def _get(key, default):
    """Saved suggestions; if the cache can't be read, Review still works without them."""
    try:
        return cache.get(key) or default
    except Exception as e:
        log.warning("review cache: %s", e)
        return default


def ai_saved(user):
    return _get(_cache_key(user), {})


def add_suggestions(user, groups):
    """Adds "suggested" (a category or None) and "suggested_by" to each group."""
    from .statement_import import EXPENSE_RULES, _history_key, _match
    from .models import Expense
    allowed = set(usable(user)) - UNSORTED
    votes = {}
    for title, cat in Expense.objects.filter(user=user).exclude(category__in=UNSORTED) \
                                     .values_list("title", "category")[:5000]:
        votes.setdefault(_history_key(title), {}).setdefault(cat, 0)
        votes[_history_key(title)][cat] += 1
    saved = ai_saved(user)
    for g in groups:
        cat, by = None, None
        v = votes.get(_history_key(g["merchant"]))
        if v:
            cat, by = max(v, key=v.get), "history"
        if not cat:
            cat = _match(EXPENSE_RULES, f"{g['merchant']} {g.get('sample', '')}", None)
            by = "rules" if cat else None
        if not cat and g["merchant"].lower() in saved:
            cat, by = saved[g["merchant"].lower()], "ai"
        if cat not in allowed:
            cat, by = None, None
        g["suggested"], g["suggested_by"] = cat, by
    return groups


def ai_available(user):
    from django.conf import settings
    from financial_planner.access import can_use
    return bool(getattr(settings, "ANTHROPIC_API_KEY", "")) and can_use(user, "aurora")


def _ask(prompt):
    import anthropic
    from django.conf import settings
    client = anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY)
    msg = client.messages.create(model=settings.ANTHROPIC_MODEL, max_tokens=2000,
                                 messages=[{"role": "user", "content": prompt}])
    return "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")


def ai_suggest(user, groups):
    """One AI call for the merchants with no suggestion. Returns how many it filled in."""
    allowed = sorted(set(usable(user)) - UNSORTED)
    todo = [g for g in groups if not g.get("suggested")][:AI_MAX]
    if not todo:
        return 0
    lines = "\n".join(f"{i}. {g['merchant']} | {g.get('sample', '')} | ${g['total']} over {g['count']} charge(s)"
                      for i, g in enumerate(todo, 1))
    prompt = ("These are card and bank statement charges from Canada. For each, pick the most likely spending "
              "category from this list only: " + ", ".join(allowed) + ".\n"
              "If you can't tell with reasonable confidence (a code, a person's name, a vague payment), use null.\n"
              "Reply with only a JSON object mapping the number to the category, e.g. {\"1\": \"Food & Dining\", \"2\": null}.\n\n"
              + lines)
    try:
        text = _ask(prompt)
    except Exception as e:                                       # network, key, rate limit
        log.warning("review ai suggest: %s", e)
        raise RuntimeError("Aurora couldn't suggest categories just now. Try again in a minute.")
    m = re.search(r"\{.*\}", text, re.S)
    try:
        answer = json.loads(m.group(0)) if m else {}
    except ValueError:
        answer = {}
    saved = ai_saved(user)
    n = 0
    for i, g in enumerate(todo, 1):
        cat = answer.get(str(i))
        if cat in allowed:
            saved[g["merchant"].lower()] = cat
            n += 1
    cache.set(_cache_key(user), saved, AI_DAYS * 86400)
    return n


def accept_all(user, items):
    """items = [{merchant, ids, category}] for "Saved as Other" groups: each becomes a rule
    (or just those rows, for bank wording), as if picked one by one."""
    from .review import resolve
    done = 0
    for it in items or []:
        r = resolve(user, "categorize", ids=it.get("ids") or [], category=it.get("category") or "",
                    merchant=str(it.get("merchant") or "")[:200], remember=True)
        done += 1 if r["ok"] else 0
    return done


# ── "Check every category": Aurora looks over merchants that already have a category ──

RECHECK_BATCH = 80
RECHECK_MAX = 400


def _recheck_key(user):
    return f"review-recheck:{user.id}"


def recheck_saved(user):
    """[{merchant, current, suggested, count, total, ids}] still waiting for an answer."""
    from .models import ReviewDismissed
    items = _get(_recheck_key(user), [])
    gone = set(ReviewDismissed.objects.filter(user=user, key__startswith="recheck:").values_list("key", flat=True))
    return [i for i in items if f"recheck:{i['merchant'].lower()}"[:200] not in gone]


def _merchant_groups(user):
    from decimal import Decimal
    from .models import Expense
    from .review import _key
    groups = {}
    for e in Expense.objects.filter(user=user).exclude(category__in=UNSORTED).only("id", "title", "category", "amount"):
        k = _key(e.title)
        g = groups.setdefault((k.lower(), e.category), {"merchant": k, "current": e.category, "count": 0,
                                                         "total": Decimal("0"), "ids": []})
        g["count"] += 1
        g["total"] += abs(e.amount)
        g["ids"].append(e.id)
    return sorted(groups.values(), key=lambda g: -g["total"])[:RECHECK_MAX]


def recheck(user):
    """Asks the AI, in batches at once, which merchants look filed under the wrong category.
    Saves what it finds for a week (shown in Review). Returns how many it flagged."""
    from concurrent.futures import ThreadPoolExecutor
    allowed = sorted(set(usable(user)) - UNSORTED)
    groups = _merchant_groups(user)
    batches = [groups[i:i + RECHECK_BATCH] for i in range(0, len(groups), RECHECK_BATCH)]

    def ask(batch):
        lines = "\n".join(f"{i}. {g['merchant']} | now: {g['current']}" for i, g in enumerate(batch, 1))
        prompt = ("These merchants from a person's Canadian bank and card statements are filed under the categories "
                  "shown. Allowed categories: " + ", ".join(allowed) + ".\n"
                  "List ONLY the ones that are clearly in the wrong category, with the right one from the allowed list. "
                  "Leave out anything that's reasonable or unclear (codes, people's names, vague payments).\n"
                  "Reply with only a JSON object mapping the number to the better category, e.g. {\"4\": \"Insurance\"}, "
                  "or {} if all look right.\n\n" + lines)
        m = re.search(r"\{.*\}", _ask(prompt), re.S)
        try:
            return json.loads(m.group(0)) if m else {}
        except ValueError:
            return {}

    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            answers = list(pool.map(ask, batches))
    except Exception as e:
        log.warning("review recheck: %s", e)
        raise RuntimeError("Aurora couldn't check the categories just now. Try again in a minute.")
    found = []
    for batch, answer in zip(batches, answers):
        for i, g in enumerate(batch, 1):
            better = answer.get(str(i)) if isinstance(answer, dict) else None
            if better in allowed and better != g["current"]:
                found.append({"merchant": g["merchant"], "current": g["current"], "suggested": better,
                              "count": g["count"], "total": str(g["total"]), "ids": g["ids"][:500]})
    cache.set(_recheck_key(user), found, AI_DAYS * 86400)
    return len(found)


def recheck_answer(user, merchant, accept, category=""):
    """Accept: those expenses move to the category (and a rule for future statements,
    unless it's bank wording). Keep: it won't be suggested again."""
    from django.db import transaction
    from .models import Expense, ReviewDismissed, StatementTransaction
    from .review import GENERIC, _rule
    item = next((i for i in recheck_saved(user) if i["merchant"].lower() == str(merchant).lower()), None)
    if item is None:
        return {"ok": False, "message": "That suggestion isn't there any more."}
    cat = category or item["suggested"]
    if accept and cat not in usable(user):
        return {"ok": False, "message": f"'{cat}' isn't one of your categories."}
    with transaction.atomic():
        if accept:
            n = Expense.objects.filter(user=user, id__in=item["ids"]).update(category=cat)
            StatementTransaction.objects.filter(user=user, expense_id__in=item["ids"]).update(category=cat)
            if not GENERIC.match(item["merchant"]) and len(item["merchant"]) >= 3:
                _rule(user, item["merchant"], category=cat)
        ReviewDismissed.objects.get_or_create(user=user, key=f"recheck:{item['merchant'].lower()}"[:200])
    return {"ok": True, "message": f"Moved {n} from {item['merchant']} to {cat}." if accept
            else f"Kept {item['merchant']} as {item['current']}."}


def accept_suggestions(user, merchants=None):
    """Applies the waiting suggestions: "Saved as Other" groups that have one, and the
    check's misfiled merchants. merchants: only these names (None = all). Returns a count."""
    from .review import to_review
    want = {m.lower() for m in merchants} if merchants else None
    pick = lambda name: want is None or name.lower() in want
    groups = [g for g in add_suggestions(user, to_review(user))
              if g["kind"] == "uncategorized" and g["suggested"] and pick(g["merchant"])]
    n = accept_all(user, [{"merchant": g["merchant"], "ids": g["ids"], "category": g["suggested"]} for g in groups])
    for item in recheck_saved(user):
        if pick(item["merchant"]) and recheck_answer(user, item["merchant"], True)["ok"]:
            n += 1
    return n
