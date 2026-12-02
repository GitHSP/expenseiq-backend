"""
Canadian citizenship day counting (physical presence), the way IRCC's own
calculator does it:
  - the 5 years before the day you apply count;
  - each day in Canada as a permanent resident is 1 day;
  - each day in Canada before that, on a permit or as a protected person, is
    half a day, at most 365 days in all;
  - 1,095 days are needed;
  - the day you leave and the day you come back both count as days in Canada.
Also: gaps in the address and work/study history, days in each country, tax
years filed (3 of the 5 years are needed), long stays abroad that may need a
police certificate, and a ready-to-apply checklist.
Glacier helps keep the record; IRCC's calculator is the final word.
"""
from datetime import date, timedelta

NEEDED = 1095
TAX_YEARS_NEEDED = 3
POLICE_DAYS = 183           # in a row, in one country, in the last 4 years
HALF_CAP = 365
SEARCH_YEARS = 6


def years_before(d, n):
    try:
        return d.replace(year=d.year - n)
    except ValueError:                                           # Feb 29
        return d.replace(year=d.year - n, day=28)


def away_days(trips, upto):
    """Every day spent outside Canada (not counting the days you leave and come back).
    A trip with no return date counts as away up to `upto`."""
    out = set()
    for t in trips:
        end = t.returned or (upto + timedelta(days=1))
        d = t.left + timedelta(days=1)
        while d < end and d <= upto:
            out.add(d)
            d += timedelta(days=1)
    return out


def _covered(stays, pr_date, d):
    for s in stays:
        end = s.end or (pr_date - timedelta(days=1) if pr_date else None)
        if s.start <= d and (end is None or d <= end):
            return True
    return False


def count(profile, trips, stays, apply_on):
    """Days that count for an application on `apply_on`."""
    pr = profile.pr_date if profile else None
    start, end = years_before(apply_on, 5), apply_on - timedelta(days=1)
    away = away_days(trips, end)
    full = half = 0
    d = start
    while d <= end:
        if d not in away:
            if pr and d >= pr:
                full += 1
            elif _covered(stays, pr, d):
                half += 1
        d += timedelta(days=1)
    credit = min(half // 2, HALF_CAP)
    return {"from": start.isoformat(), "to": end.isoformat(), "full_days": full, "half_days": half,
            "half_credit": credit, "total": full + credit, "needed": NEEDED, "left": max(NEEDED - full - credit, 0)}


def earliest(profile, trips, stays, today):
    """The first day from today you could apply, if you stay in Canada apart from
    the trips you've entered (including future ones). None if not within 6 years."""
    pr = profile.pr_date if profile else None
    if not pr:
        return None
    first = years_before(today, 5)
    last = today + timedelta(days=365 * SEARCH_YEARS)
    away = away_days(trips, last)
    # Each day's value: 2 = PR day in Canada, 1 = half day before PR, 0 = nothing.
    n = (last - first).days + 1
    full, half = [0] * (n + 1), [0] * (n + 1)              # running totals
    for i in range(n):
        d = first + timedelta(days=i)
        here = d not in away
        f = 1 if here and d >= pr else 0
        h = 1 if here and d < pr and _covered(stays, pr, d) else 0
        full[i + 1], half[i + 1] = full[i] + f, half[i] + h
    d = today
    while d <= last - timedelta(days=1):
        a = (years_before(d, 5) - first).days                 # window [d - 5y, d - 1]
        b = (d - first).days
        total = (full[b] - full[a]) + min((half[b] - half[a]) // 2, HALF_CAP)
        if total >= NEEDED:
            return d
        d += timedelta(days=1)
    return None


def _ranges(rows, today):
    return sorted((r.start, min(r.end or today, today)) for r in rows if r.start <= today)


def gaps(rows, start, today):
    """Stretches between `start` and today that no row covers (1+ days)."""
    out, cursor = [], start
    for a, b in _ranges(rows, today):
        if b < cursor:
            continue
        if a > cursor:
            out.append({"from": cursor.isoformat(), "to": (a - timedelta(days=1)).isoformat(), "days": (a - cursor).days})
        cursor = max(cursor, b + timedelta(days=1))
    if cursor <= today:
        out.append({"from": cursor.isoformat(), "to": today.isoformat(), "days": (today - cursor).days + 1})
    return out


def by_country(trips, start, today):
    """Days away in each country since `start` (as written on the trip)."""
    out = {}
    for t in trips:
        a, b = max(t.left + timedelta(days=1), start), min(t.returned or today, today + timedelta(days=1))
        days = (b - a).days
        if days > 0:
            key = t.destination.strip() or "Unknown"
            out[key] = out.get(key, 0) + days
    return [{"country": k, "days": v} for k, v in sorted(out.items(), key=lambda kv: -kv[1])]


def tax_years(today):
    """Finished tax years that fall (at least partly) in the 5 years before today
    (this year's return can't be filed until next year)."""
    return list(range(years_before(today, 5).year, today.year))


def long_stays(trips, today):
    """Single trips of 183+ days in a row that overlap the last 4 years."""
    since = years_before(today, 4)
    out = []
    for t in trips:
        days = trip_days(t, today)
        if days and days >= POLICE_DAYS and (t.returned or today) > since:
            out.append({"country": t.destination, "days": days, "left": t.left.isoformat(),
                        "returned": t.returned.isoformat() if t.returned else None})
    return out


def trip_days(t, today=None):
    """Days outside Canada on a trip (not the days you leave and return)."""
    end = t.returned or today
    return max((end - t.left).days - 1, 0) if end else None


def summary(user, today):
    from .citizen_models import Activity, Address, CitizenProfile, Stay, Trip
    profile = CitizenProfile.objects.filter(user=user).first()
    trips, stays = list(Trip.objects.filter(user=user)), list(Stay.objects.filter(user=user))
    years = tax_years(today)
    filed = sorted(y for y in (profile.tax_years_filed if profile else []) if y in years)
    addr_gaps = gaps(Address.objects.filter(user=user), years_before(today, 5), today)
    work_gaps = gaps(Activity.objects.filter(user=user), years_before(today, 5), today)
    police = long_stays(trips, today)
    now = count(profile, trips, stays, today)
    when = earliest(profile, trips, stays, today)
    window = years_before(today, 5)
    away_now = next((t for t in trips if t.left < today and (t.returned is None or t.returned > today)), None)
    return {
        "today": today.isoformat(),
        "pr_date": profile.pr_date.isoformat() if profile and profile.pr_date else None,
        "counted": now,
        "eligible_now": now["total"] >= NEEDED,
        "eligible_on": when.isoformat() if when else None,
        "away_now": {"id": away_now.id, "destination": away_now.destination} if away_now else None,
        "next_trip": next(({"id": t.id, "destination": t.destination, "left": t.left.isoformat()}
                           for t in sorted(trips, key=lambda t: t.left) if t.left >= today), None),
        "gaps": {"addresses": addr_gaps, "activities": work_gaps},
        "countries": by_country(trips, window, today),
        "taxes": {"years": years, "filed": filed, "needed": TAX_YEARS_NEEDED},
        "language_proof": profile.language_proof if profile else "",
        "police": police,
        "has_stays": bool(stays),
        # What the application needs, each done or not (IRCC's checklist is the final word).
        "checklist": [
            {"id": "days", "label": f"{NEEDED:,} days in Canada", "done": now["total"] >= NEEDED},
            {"id": "taxes", "label": f"Taxes filed for {TAX_YEARS_NEEDED} of the last 5 years", "done": len(filed) >= TAX_YEARS_NEEDED},
            {"id": "language", "label": "Proof of English or French", "done": bool(profile and profile.language_proof)},
            {"id": "addresses", "label": "Addresses for 5 years, no gaps", "done": not addr_gaps},
            {"id": "activities", "label": "Work and study for 5 years, no gaps", "done": not work_gaps},
            {"id": "police", "label": "Police certificates", "done": not police,
             "note": ", ".join(sorted({p["country"] for p in police})) if police else ""},
        ],
    }
