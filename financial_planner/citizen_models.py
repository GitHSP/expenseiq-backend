"""
Citizenship record: what a Canadian citizenship application asks for over the
last five years. Trips outside Canada, time in Canada before permanent
residence (counts as half days), home addresses, and work and study.
The day counting is in citizenship.py.
"""
from django.conf import settings
from django.db import models


class CitizenProfile(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="citizen_profile")
    pr_date = models.DateField(null=True, blank=True)          # the day you became a permanent resident
    notes = models.TextField(blank=True, default="")
    tax_years_filed = models.JSONField(default=list, blank=True)        # e.g. [2022, 2023, 2024]
    language_proof = models.CharField(max_length=200, blank=True, default="")   # e.g. "Diploma, Seneca College, 2022"
    updated_at = models.DateTimeField(auto_now=True)


class Trip(models.Model):
    """Time outside Canada. returned = null: still away (or no return booked)."""
    REASONS = [("vacation", "Vacation"), ("family", "Family"), ("work", "Work"), ("study", "Study"), ("other", "Other")]
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="trips")
    left = models.DateField()
    returned = models.DateField(null=True, blank=True)
    destination = models.CharField(max_length=80)              # country (or countries)
    reason = models.CharField(max_length=10, choices=REASONS, default="vacation")
    notes = models.CharField(max_length=200, blank=True, default="")

    class Meta:
        ordering = ["-left"]


class Stay(models.Model):
    """Time in Canada before permanent residence, on a permit or as a visitor."""
    STATUSES = [("work", "Work permit"), ("study", "Study permit"), ("visitor", "Visitor"),
                ("protected", "Protected person"), ("other", "Other")]
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="stays")
    start = models.DateField()
    end = models.DateField(null=True, blank=True)              # null: until you became a PR
    status = models.CharField(max_length=10, choices=STATUSES, default="work")
    notes = models.CharField(max_length=200, blank=True, default="")

    class Meta:
        ordering = ["-start"]


class Address(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="addresses")
    start = models.DateField()
    end = models.DateField(null=True, blank=True)              # null: you live here now
    street = models.CharField(max_length=150)
    city = models.CharField(max_length=80)
    region = models.CharField(max_length=60, blank=True, default="")      # province / state
    postal = models.CharField(max_length=20, blank=True, default="")
    country = models.CharField(max_length=60, default="Canada")

    class Meta:
        ordering = ["-start"]


class Activity(models.Model):
    """Work, study, or time without either: the history has to have no gaps."""
    KINDS = [("work", "Work"), ("study", "Study"), ("self", "Self-employed"),
             ("none", "Not working"), ("other", "Other")]
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="citizen_activities")
    kind = models.CharField(max_length=6, choices=KINDS, default="work")
    name = models.CharField(max_length=120, blank=True, default="")      # employer or school
    role = models.CharField(max_length=120, blank=True, default="")      # job title or program
    city = models.CharField(max_length=80, blank=True, default="")
    country = models.CharField(max_length=60, default="Canada")
    start = models.DateField()
    end = models.DateField(null=True, blank=True)              # null: still there

    class Meta:
        ordering = ["-start"]


class TravelDoc(models.Model):
    """Passports and travel documents held in the last 5 years (the form asks for
    each). The number is stored encrypted (same key as Documents)."""
    KINDS = [("passport", "Passport"), ("pr_card", "PR card"), ("travel_doc", "Other travel document")]
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="travel_docs")
    kind = models.CharField(max_length=12, choices=KINDS, default="passport")
    country = models.CharField(max_length=60, blank=True, default="")
    number_sealed = models.TextField(blank=True, default="")
    issued = models.DateField(null=True, blank=True)
    expires = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ["-issued"]


def seal(text):
    from .documents import _fernet
    return _fernet().encrypt(text.encode()).decode() if text else ""


def unseal(token):
    from cryptography.fernet import InvalidToken
    from .documents import _fernet
    try:
        return _fernet().decrypt(token.encode()).decode() if token else ""
    except InvalidToken:
        return ""
