"""
Aurora reads a policy's documents (yearly or quarterly statements, the
contract, the illustration) and fills in its plan: the fund values and each
statement year, or, for a policy with no plan yet, the whole plan.

The reading streams back to the app as it happens (newline-separated JSON):
  {"t": "step", "text": ...}    what's happening
  {"t": "text", "text": ...}    Aurora's words and the data, as she writes them
  {"t": "done", "plan": ..., "summary": ...}   the plan with what she found,
                                               checked, NOT saved
  {"t": "error", "text": ...}
The user looks it over and saves it with the usual plan update.
"""
import json
import logging
import re

import anthropic
from django.conf import settings

from .documents import load
from .policy_plan import PlanError, validate_plan
from .redact import pdf_text, redact

log = logging.getLogger(__name__)

MAX_DOCS = 4
MAX_BYTES = 24 * 1024 * 1024          # all the files together
MAX_CHARS = 150_000                   # of text from one document

SCHEMA = """The plan is JSON:
- face: the cover (death benefit amount), issue_age, premium (a month), pay_until_age (null = for life),
  premium_tax (e.g. 0.02 for 2%), monthly_fee (the policy fee a month), bonus (% a year added to growth, else 0),
  death_benefit: "level" (cover, the fund inside it) or "plus_fund" (cover plus the fund),
  rates: returns to project, e.g. [4, 6, 8]
- coi: the cost of insurance table: {"unit": "yearly_per_1000" or "monthly_per_1000", "by": "policy_year" or "age",
  "start": the first policy year or age in the list, "rates": [...]}
- riders: [{"name", "monthly", "until_age"}]
- surrender: the surrender charge for policy year 1, 2, ... ([] if none)
- values: [{"date": "YYYY-MM-DD", "fund": total fund value on that date}], every date a statement shows
- years: one per policy year with a yearly statement: {"from", "to", "premiums" (paid in the year),
  "charges" (everything deducted from the fund except premium tax: cost of insurance, policy fee, riders),
  "tax" (premium tax), "growth" (interest credited plus any bonus; can be negative),
  "fund_start", "fund_end"}
- illustration: {"rate": %, "rows": [{"year", "age", "deposit", "value", "surrender", "death_benefit"}]}
- note: one short line on where the figures came from"""

SYSTEM = f"""You are Aurora, reading a person's own life insurance documents for their personal finance app.
{SCHEMA}

You get the documents' text only. The person's details are blanked out as [NAME], [NUMBER], [ADDRESS],
[POSTCODE], [PHONE], [EMAIL], [DOB]: leave them be, never try to work them out, and never mention them.

Rules:
- Take every figure exactly as printed. Never guess; leave out what isn't in the documents.
- Dates as YYYY-MM-DD. Amounts as plain numbers (no $ or commas).
- A yearly statement gives one "years" row and its values. A quarterly or monthly statement gives values only.
  A month-by-month table gives one value per month-end.
- Check that a year adds up: fund_start + premiums + growth - charges - tax = fund_end. Say if it doesn't.

Write first, for the person watching, 3 to 8 short lines, each starting with "> ", saying what you're reading
and the key figures you found (period, fund at the start and end, premiums, deductions, growth). Plain words.
Then the data in one ```json block, holding only what you found: {{"values": [...], "years": [...]}}, and the
plan's other fields only when asked for the whole plan. Nothing after the block."""


def _find_json(text):
    m = re.search(r"```json\s*(\{.*\})\s*```", text, re.S) or re.search(r"(\{.*\})", text, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def merge(plan, found):
    """The plan with what was found: values by date and years by start date
    (a newer reading replaces an older one); other fields only fill a plan
    that has none (a plan already set up keeps its own)."""
    plan = dict(plan or {})
    whole = not plan.get("coi")
    out = dict(plan)
    if whole:
        for k, v in found.items():
            if k not in ("values", "years"):
                out[k] = v
    vals = {v["date"]: v for v in plan.get("values", []) if isinstance(v, dict) and v.get("date")}
    for v in found.get("values") or []:
        if isinstance(v, dict) and v.get("date"):
            vals[str(v["date"])] = {"date": str(v["date"]), "fund": v.get("fund")}
    out["values"] = sorted(vals.values(), key=lambda v: v["date"])
    years = {y["from"]: y for y in plan.get("years", []) if isinstance(y, dict) and y.get("from")}
    for y in found.get("years") or []:
        if isinstance(y, dict) and y.get("from"):
            years[str(y["from"])] = {k: y.get(k) for k in ("from", "to", "premiums", "charges", "tax", "growth",
                                                         "fund_start", "fund_end")}
    out["years"] = sorted(years.values(), key=lambda y: y["from"])
    return out


def summarize_change(before, after):
    old_v = {v["date"] for v in (before or {}).get("values", [])}
    old_y = {y["from"] for y in (before or {}).get("years", [])}
    new_v = [v for v in after.get("values", []) if v["date"] not in old_v]
    new_y = [y for y in after.get("years", []) if y["from"] not in old_y]
    latest = after["values"][-1] if after.get("values") else None
    return {"whole_plan": not (before or {}).get("coi"),
            "values_added": len(new_v), "years_added": new_y,
            "years_updated": len([y for y in after.get("years", []) if y["from"] in old_y]),
            "latest": latest}


def _event(**kw):
    return json.dumps(kw) + "\n"


def read_stream(inv, docs):
    """Yields the events above. `docs` are the user's own Document rows.
    Aurora gets only each PDF's text, with the user's personal details
    blanked out (redact.py), never the file itself."""
    yield _event(t="step", text=f"Opening {len(docs)} document{'s' if len(docs) != 1 else ''}")
    content, total, hidden = [], 0, {}
    for n, d in enumerate(docs, 1):
        if d.content_type != "application/pdf":
            yield _event(t="error", text=f"{d.name} is a photo. Aurora reads PDFs only, so your details can be hidden first.")
            return
        raw = load(d.stored_as)
        if raw is None:
            yield _event(t="error", text=f"Couldn't open {d.name}.")
            return
        total += len(raw)
        if total > MAX_BYTES:
            yield _event(t="error", text="Those files are too big to read together. Pick fewer.")
            return
        try:
            text = pdf_text(raw)
        except Exception:                                  # a damaged or locked PDF
            log.warning("plan reader: couldn't read the text of document %s", d.id)
            text = ""
        if not text.strip():
            yield _event(t="error", text=f"{d.name} has no text in it (a scan?). Aurora only reads PDFs with text.")
            return
        clean, counts = redact(text, inv.user)
        for k, v in counts.items():
            hidden[k] = hidden.get(k, 0) + v
        content.append({"type": "text", "text": f"=== Document {n} ({d.get_kind_display()}) ===\n{clean[:MAX_CHARS]}"})
        yield _event(t="step", text=f"Took the text out of document {n} ({text.count('--- page ')} pages)")
    if hidden:
        yield _event(t="step", text="Hid your details: " + ", ".join(f"{k} ×{v}" for k, v in hidden.items()),
                     hidden=hidden)
    else:
        yield _event(t="step", text="Checked for personal details: none found")

    plan = inv.plan or {}
    whole = not plan.get("coi")
    known = {k: plan.get(k) for k in ("face", "issue_age", "premium", "premium_tax", "monthly_fee", "death_benefit")} if not whole else {}
    ask = (f"Policy: {inv.name} ({inv.provider or 'insurer not given'}), started {inv.start_date.isoformat()}, "
           f"premium {inv.payment} {inv.currency} {inv.payment_frequency}.\n")
    if whole:
        ask += "This policy has no plan yet: give the whole plan, every field you can find.\n"
    else:
        ask += ("The plan is set up already: " + json.dumps(known) +
                f". It has {len(plan.get('values', []))} fund values (latest "
                f"{plan['values'][-1]['date'] if plan.get('values') else 'none'}) and years from: "
                f"{[y['from'] for y in plan.get('years', [])]}. Give the values and years in these documents.\n")
    content.append({"type": "text", "text": ask})

    yield _event(t="step", text="Aurora is reading")
    client = anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY)
    text = ""
    try:
        with client.messages.stream(model=settings.ANTHROPIC_MODEL, max_tokens=16000, system=SYSTEM,
                                    messages=[{"role": "user", "content": content}]) as stream:
            for chunk in stream.text_stream:
                text += chunk
                yield _event(t="text", text=chunk)
    except anthropic.APIError as e:
        log.warning("plan reader: %s", e)
        yield _event(t="error", text="Aurora couldn't read it just now. Try again in a minute.")
        return

    yield _event(t="step", text="Checking the figures")
    found = _find_json(text)
    if not found:
        yield _event(t="error", text="Aurora didn't return the data in a form the app can use. Try again.")
        return
    try:
        merged = validate_plan(merge(plan, found))
    except PlanError as e:
        yield _event(t="error", text=f"The figures didn't pass the check: {e}")
        return
    yield _event(t="done", plan=merged, summary=summarize_change(plan, merged))
