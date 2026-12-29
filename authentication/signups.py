"""
New accounts wait for an admin's approval: signing up saves the account
switched off, emails the admins, and it can't sign in until one of them
approves it on the Users page.
"""
import logging

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import send_mail
from django.db import transaction
from rest_framework import status
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import SignupRequest

logger = logging.getLogger(__name__)
MAX_WAITING = 20            # so a script can't fill the list (or the admins' inbox)
WAITING = "Your account is waiting for approval. You'll get an email when it's ready."


def is_waiting(user):
    return not user.is_active and SignupRequest.objects.filter(user=user).exists()


def is_full():
    return SignupRequest.objects.count() >= MAX_WAITING


def _mail(subject, body, to):
    """An email that can't go out never stops the sign-up or the approval."""
    if not to:
        return False
    try:
        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, to)
        return True
    except Exception:
        logger.exception("Couldn't send a sign-up email")
        return False


def tell_admins(user):
    admins = get_user_model().objects.filter(is_staff=True, is_active=True).exclude(email="")
    _mail("Glacier: someone wants to join",
          f"{user.username} ({user.email}) signed up and is waiting for you.\n\n"
          f"Open Glacier, then Users, to approve or decline: {settings.FRONTEND_URL}\n\n"
          "They can't sign in until you approve them.",
          [a.email for a in admins])


def waiting_json():
    return [{"id": r.user_id, "email": r.user.email, "username": r.user.username, "asked": r.created_at.isoformat()}
            for r in SignupRequest.objects.select_related("user").order_by("created_at")]


class SignupsView(APIView):
    """GET /api/auth/signups/ - who's waiting (admins only)."""
    permission_classes = [IsAdminUser]

    def get(self, request):
        return Response({"waiting": waiting_json()})


class SignupView(APIView):
    """POST /api/auth/signups/<user id>/ approves; DELETE declines (removes that account).
    Both only work on someone still waiting."""
    permission_classes = [IsAdminUser]

    def _waiting(self, pk):
        return SignupRequest.objects.select_related("user").filter(user_id=pk, user__is_active=False).first()

    def post(self, request, pk):
        row = self._waiting(pk)
        if row is None:
            return Response({"error": "They aren't waiting any more."}, status=status.HTTP_404_NOT_FOUND)
        user = row.user
        with transaction.atomic():
            user.is_active = True
            user.save(update_fields=["is_active"])
            row.delete()
        emailed = _mail("Your Glacier account is ready",
                        f"Hi {user.username},\n\nYour account was approved. Sign in here: {settings.FRONTEND_URL}\n",
                        [user.email])
        return Response({"waiting": waiting_json(), "emailed": emailed})

    def delete(self, request, pk):
        row = self._waiting(pk)
        if row is None:
            return Response({"error": "They aren't waiting any more."}, status=status.HTTP_404_NOT_FOUND)
        row.user.delete()
        return Response({"waiting": waiting_json()})
