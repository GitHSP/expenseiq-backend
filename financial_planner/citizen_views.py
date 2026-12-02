"""
Citizenship API (/api/fp/citizen/):
  GET  /citizen/                 everything: key dates, the day count, the lists
  PUT  /citizen/                 pr_date, notes
  POST /citizen/<kind>/          add a trip, stay, address or activity
  PATCH, DELETE /citizen/<kind>/<id>/
"""
from datetime import date

from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from . import citizenship
from .citizen_models import Activity, Address, CitizenProfile, Stay, TravelDoc, Trip, seal, unseal
from .day_views import local_now

MAX_ROWS = 500


class Bad(ValueError):
    pass


def _date(v, field, required=False):
    if v in (None, ""):
        if required:
            raise Bad(f"{field} is needed.")
        return None
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        raise Bad(f"{field} must be a date like 2026-12-02.")


def _text(v, field, size, required=False):
    v = str(v or "").strip()
    if required and not v:
        raise Bad(f"{field} is needed.")
    return v[:size]


def _choice(v, choices, default):
    return v if v in dict(choices) else default


def _iso(d):
    return d.isoformat() if d else None


# Each list: its model, the dates that make a range, and how a row is read and written.
KINDS = {
    "trips": {
        "model": Trip, "start": "left", "end": "returned",
        "json": lambda t, today: {"id": t.id, "left": _iso(t.left), "returned": _iso(t.returned),
                                  "destination": t.destination, "reason": t.reason, "notes": t.notes,
                                  "days_away": citizenship.trip_days(t, today)},
        "fields": lambda d: {"left": _date(d.get("left"), "Date you left", True), "returned": _date(d.get("returned"), "Date you came back"),
                             "destination": _text(d.get("destination"), "Where you went", 80, True),
                             "reason": _choice(d.get("reason"), Trip.REASONS, "vacation"), "notes": _text(d.get("notes"), "notes", 200)},
    },
    "stays": {
        "model": Stay, "start": "start", "end": "end",
        "json": lambda s, today: {"id": s.id, "start": _iso(s.start), "end": _iso(s.end), "status": s.status, "notes": s.notes},
        "fields": lambda d: {"start": _date(d.get("start"), "From", True), "end": _date(d.get("end"), "To"),
                             "status": _choice(d.get("status"), Stay.STATUSES, "work"), "notes": _text(d.get("notes"), "notes", 200)},
    },
    "addresses": {
        "model": Address, "start": "start", "end": "end",
        "json": lambda a, today: {"id": a.id, "start": _iso(a.start), "end": _iso(a.end), "street": a.street, "city": a.city,
                                  "region": a.region, "postal": a.postal, "country": a.country},
        "fields": lambda d: {"start": _date(d.get("start"), "From", True), "end": _date(d.get("end"), "To"),
                             "street": _text(d.get("street"), "Street", 150, True), "city": _text(d.get("city"), "City", 80, True),
                             "region": _text(d.get("region"), "Province", 60), "postal": _text(d.get("postal"), "Postal code", 20),
                             "country": _text(d.get("country"), "Country", 60) or "Canada"},
    },
    "passports": {
        "model": TravelDoc, "start": "issued", "end": "expires",
        "json": lambda t, today: {"id": t.id, "kind": t.kind, "country": t.country, "number": unseal(t.number_sealed),
                                  "issued": _iso(t.issued), "expires": _iso(t.expires)},
        "fields": lambda d: {"kind": _choice(d.get("kind"), TravelDoc.KINDS, "passport"),
                             "country": _text(d.get("country"), "Country", 60),
                             "number_sealed": seal(_text(d.get("number"), "Number", 40)),
                             "issued": _date(d.get("issued"), "Issued"), "expires": _date(d.get("expires"), "Expires")},
    },
    "activities": {
        "model": Activity, "start": "start", "end": "end",
        "json": lambda a, today: {"id": a.id, "kind": a.kind, "name": a.name, "role": a.role, "city": a.city,
                                  "country": a.country, "start": _iso(a.start), "end": _iso(a.end)},
        "fields": lambda d: {"kind": _choice(d.get("kind"), Activity.KINDS, "work"), "name": _text(d.get("name"), "Name", 120),
                             "role": _text(d.get("role"), "Role", 120), "city": _text(d.get("city"), "City", 80),
                             "country": _text(d.get("country"), "Country", 60) or "Canada",
                             "start": _date(d.get("start"), "From", True), "end": _date(d.get("end"), "To")},
    },
}


def _check_range(spec, values):
    a, b = values.get(spec["start"]), values.get(spec["end"])
    if a and b and b < a:
        raise Bad("The end date is before the start date.")


def overview(user):
    today = local_now(user).date()
    out = citizenship.summary(user, today)
    profile = CitizenProfile.objects.filter(user=user).first()
    out["notes"] = profile.notes if profile else ""
    for name, spec in KINDS.items():
        out[name] = [spec["json"](r, today) for r in spec["model"].objects.filter(user=user)]
    return out


class CitizenView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(overview(request.user))

    def put(self, request):
        try:
            profile, _ = CitizenProfile.objects.get_or_create(user=request.user)
            if "pr_date" in request.data:
                profile.pr_date = _date(request.data.get("pr_date"), "PR date")
            if "notes" in request.data:
                profile.notes = str(request.data.get("notes") or "")[:4000]
            if "language_proof" in request.data:
                profile.language_proof = str(request.data.get("language_proof") or "").strip()[:200]
            if "tax_years_filed" in request.data:
                years = request.data.get("tax_years_filed")
                if not isinstance(years, list) or not all(isinstance(y, int) and 1990 <= y <= 2100 for y in years):
                    raise Bad("tax_years_filed must be a list of years.")
                profile.tax_years_filed = sorted(set(years))
            profile.save()
        except Bad as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(overview(request.user))


class CitizenListView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, kind):
        spec = KINDS.get(kind)
        if not spec:
            return Response({"error": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        if spec["model"].objects.filter(user=request.user).count() >= MAX_ROWS:
            return Response({"error": "That list is full (500)."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            values = spec["fields"](request.data)
            _check_range(spec, values)
        except Bad as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        spec["model"].objects.create(user=request.user, **values)
        return Response(overview(request.user), status=status.HTTP_201_CREATED)


class CitizenDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def _row(self, request, kind, pk):
        spec = KINDS.get(kind)
        row = spec["model"].objects.filter(user=request.user, pk=pk).first() if spec else None
        return spec, row

    def patch(self, request, kind, pk):
        spec, row = self._row(request, kind, pk)
        if not row:
            return Response({"error": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        current = {**spec["json"](row, None), **request.data}
        try:
            values = spec["fields"](current)
            _check_range(spec, values)
        except Bad as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        for k, v in values.items():
            setattr(row, k, v)
        row.save()
        return Response(overview(request.user))

    def delete(self, request, kind, pk):
        spec, row = self._row(request, kind, pk)
        if row:
            row.delete()
        return Response(overview(request.user))
