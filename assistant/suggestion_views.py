from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from . import suggestions as S
from .models import SuggestionMark, SuggestionPrefs


class SuggestionsView(APIView):
    """GET /api/assistant/suggestions/?month=2026-11 - the Suggestions page (suggestions.py), this
    month without `month`. A past month has no suggestions and no AI summary.
    POST {"action": ...}:
      summary   - Aurora writes today's summary ({"again": true}: a new one)
      mark      - {"key", "state": "done" | "later"}: hide it until next month
      restore   - bring this month's hidden ones back
      targets   - {"targets": {"bills": 50, ...}} the user's own levels, or null for Glacier's
    It only ever changes this page, never the Planner."""
    permission_classes = [IsAuthenticated]

    def _page(self, user, today):
        page = S.build(user, today)
        prefs = SuggestionPrefs.objects.filter(user=user).first()
        written = prefs.summary_at if prefs and prefs.summary else None
        from financial_planner.day_views import local_now
        from expenses.models import Statement
        fresh = bool(written) and written.astimezone(local_now(user).tzinfo).date() == today \
            and not Statement.objects.filter(user=user, uploaded_at__gt=written).exists()      # new numbers since
        return page, {"text": prefs.summary if fresh else S.plain_summary(page), "by_aurora": fresh,
                      "written_at": written.isoformat() if fresh else None}

    def _reply(self, page, summary):
        return Response({k: v for k, v in page.items() if k not in ("every", "good_news", "last_month")} | {"summary": summary})

    def _start(self, request):
        from financial_planner.access import can_use
        from financial_planner.day_views import local_now
        if not can_use(request.user, "aurora"):
            return None, Response({"error": "Aurora isn't turned on for your account."}, status=status.HTTP_403_FORBIDDEN)
        return local_now(request.user).date(), None

    def get(self, request):
        today, no = self._start(request)
        if no:
            return no
        month = request.query_params.get("month")
        if month and month != f"{today:%Y-%m}":
            if month not in S.month_choices(request.user, today):
                return Response({"error": "There's nothing for that month."}, status=status.HTTP_404_NOT_FOUND)
            page = S.build_past(request.user, today, month)
            return self._reply(page, {"text": S.plain_summary(page), "by_aurora": False, "written_at": None})
        return self._reply(*self._page(request.user, today))

    def post(self, request):
        today, no = self._start(request)
        if no:
            return no
        user, data = request.user, request.data if isinstance(request.data, dict) else {}
        action, bad = data.get("action"), lambda m: Response({"error": m}, status=status.HTTP_400_BAD_REQUEST)

        if action == "restore":
            SuggestionMark.objects.filter(user=user, month=f"{today:%Y-%m}").delete()
        elif action == "targets":
            t = data.get("targets")
            if t is not None:
                if not isinstance(t, dict) or set(t) != set(S.WITH_TARGET) or not all(
                        type(v) is int and 0 <= v <= 100 for v in t.values()):
                    return bad("Each target must be a whole number from 0 to 100.")
                if sum(t.values()) > 100:
                    return bad("Together the targets can't be more than 100%.")
            SuggestionPrefs.objects.update_or_create(user=user, defaults={"targets": t})
        elif action not in ("mark", "summary"):
            return bad("Unknown action.")

        page, summary = self._page(user, today)
        if action == "mark":
            hit = next((s for s in page["every"] if s["key"] == data.get("key")), None)
            if data.get("state") not in ("done", "later") or hit is None:
                return bad("That suggestion isn't there any more.")
            SuggestionMark.objects.update_or_create(user=user, month=page["month"], key=hit["key"][:255],
                                                    defaults={"title": hit["title"][:300], "state": data["state"]})
            page["suggestions"] = [s for s in page["every"] if s["key"] != hit["key"]
                                   and s["key"] not in {h["key"] for h in page["hidden"]}][:S.MOST]
            page["hidden"] = [h for h in page["hidden"] if h["key"] != hit["key"]] + [
                {"key": hit["key"], "title": hit["title"], "state": data["state"]}]
        elif action == "summary" and (data.get("again") is True or not summary["by_aurora"]):
            prefs, _ = SuggestionPrefs.objects.get_or_create(user=user)
            tries = prefs.tries if prefs.tries_on == today else 0
            if tries >= S.SUMMARIES_A_DAY:
                return self._reply(page, {**summary, "limit": True})
            prefs.tries_on, prefs.tries = today, tries + 1       # counted first: a failed try costs too
            prefs.save(update_fields=["tries_on", "tries"])
            text = S.write_summary(page)
            if text:
                prefs.summary, prefs.summary_at = text, timezone.now()
                prefs.save(update_fields=["summary", "summary_at"])
                summary = {"text": text, "by_aurora": True, "written_at": prefs.summary_at.isoformat()}
            else:
                summary = {**summary, "failed": True}
        return self._reply(page, summary)
