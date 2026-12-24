"""The Transit tab's API (expenses/transit.py). Reading screenshots uses the AI credits, so
it's only for someone who can use Aurora; everyone sees only their own trips."""
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from . import transit
from .models import TransitTap


def _today(user):
    from financial_planner.day_views import local_now
    return local_now(user).date()


class TransitView(APIView):
    """GET ?month=2026-12: the month. POST {rows}: save trips (after the user checked them)."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(transit.summary(request.user, request.query_params.get("month")))

    def post(self, request):
        try:
            saved = transit.save_rows(request.user, request.data.get("rows"), _today(request.user))
        except transit.TransitError as e:
            return Response({"error": str(e)}, status=400)
        return Response({"saved": saved})


class TransitTapView(APIView):
    permission_classes = [IsAuthenticated]

    def delete(self, request, pk):
        gone, _ = TransitTap.objects.filter(user=request.user, pk=pk).delete()
        return Response(status=204 if gone else 404, data=None if gone else {"error": "That trip is already gone."})


class TransitReadView(APIView):
    """POST files (up to 4): what the screenshots show. Saves nothing, and keeps no picture."""
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser]

    def post(self, request):
        from .review_suggest import ai_available
        if not ai_available(request.user):
            return Response({"error": "Reading screenshots isn't available on your account."}, status=403)
        try:
            return Response({"shots": transit.read_images(request.FILES.getlist("files"))})
        except transit.TransitError as e:
            return Response({"error": str(e)}, status=400)
        except RuntimeError as e:
            return Response({"error": str(e)}, status=503)


class TransitArrangeView(APIView):
    """POST {shots}: every screenshot's rows by day, to check before saving."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        try:
            return Response({"days": transit.arrange(request.user, request.data.get("shots"), _today(request.user))})
        except transit.TransitError as e:
            return Response({"error": str(e)}, status=400)
