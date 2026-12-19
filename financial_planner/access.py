"""
Which pages each user can open, set by an admin (a staff user) on the Users
page. Someone the admin hasn't set up gets DEFAULT_PAGES; pages = null means
every page. Admins always see everything.
It's about features, not security: everyone only ever sees their own data. The
one thing also blocked on the server is Aurora, since it uses the AI credits.
"""
from django.conf import settings
from django.db import models

PAGES = ["day", "upcoming", "dashboard","expenses", "analytics", "payments", "accounts", "investments", "forecast", "activity", "citizen", "aurora",
         "wellness"]          # wellness: the private 8-week plan card in My day
DEFAULT_PAGES = ["dashboard", "expenses", "payments", "analytics"]     # Aurora is off until the admin allows it


class PageAccess(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="page_access")
    pages = models.JSONField(null=True, blank=True)          # null = all pages
    updated_at = models.DateTimeField(auto_now=True)


# The emails Glacier sends on its own, each one switched on or off per user by
# the admin. Account emails (password reset, sign-in codes) always go.
EMAILS = ["reminders", "all_clear", "weekly", "evening", "backup"]


class EmailPrefs(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="email_prefs")
    off = models.JSONField(default=list, blank=True)         # the kinds this user doesn't get
    updated_at = models.DateTimeField(auto_now=True)


def email_settings(user):
    """{kind: on?} for every kind. The evening email's switch is the one in My day."""
    off = set(getattr(EmailPrefs.objects.filter(user=user).first(), "off", None) or [])
    out = {k: k not in off for k in EMAILS}
    from .day_models import DayProfile
    prof = DayProfile.objects.filter(user=user).first()
    out["evening"] = bool(prof and prof.evening_email)
    return out


def set_email_settings(user, changes):
    from .day_models import DayProfile
    if "evening" in changes:
        prof, _ = DayProfile.objects.get_or_create(user=user)
        prof.evening_email = bool(changes["evening"])
        prof.save(update_fields=["evening_email"])
    row, _ = EmailPrefs.objects.get_or_create(user=user)
    off = set(row.off or [])
    for k, on in changes.items():
        if k != "evening":
            (off.discard if on else off.add)(k)
    row.off = [k for k in EMAILS if k in off]
    row.save()


def wants_email(user, kind):
    if not user.is_active or not user.email:
        return False
    row = EmailPrefs.objects.filter(user=user).first()
    return not (row and kind in (row.off or []))


def allowed_pages(user):
    """The pages this user can open, or None for all of them."""
    if not user or not user.is_authenticated or user.is_staff:
        return None
    row = PageAccess.objects.filter(user=user).first()
    if row is None:
        return [p for p in PAGES if p in DEFAULT_PAGES]
    return None if row.pages is None else [p for p in PAGES if p in row.pages]


def can_use(user, page):
    pages = allowed_pages(user)
    return pages is None or page in pages
