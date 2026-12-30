# assistant/models.py
#
# Phase 1 stored nothing server-side — chat lived only in the browser's
# IndexedDB. Phase 2 adds optional cross-device sync, and the server only
# ever sees ciphertext:
#
#   - EncryptionKey: the user's Data Encryption Key (DEK), wrapped by a
#     Key Encryption Key (KEK) derived from a sync passphrase the user
#     chooses on-device. That passphrase is NEVER sent here — without it,
#     this row is useless (PBKDF2 + AES-GCM, both in the browser).
#   - SyncedMessage: AES-GCM ciphertext blobs, one per chat message. The
#     plaintext, and the key that could decrypt it, never leave the
#     browser unless the user also knows the sync passphrase.
#
# A user who never turns sync on never has a row in either table.

from django.conf import settings
from django.db import models


class EncryptionKey(models.Model):
    """One wrapped DEK per user — written the first time any device turns
    sync on; read by every other device that joins that sync with the
    matching passphrase."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="assistant_encryption_key"
    )
    wrapped_dek = models.TextField()           # base64 AES-GCM ciphertext of the DEK
    wrap_iv = models.CharField(max_length=64)  # base64 IV used to wrap it
    salt = models.CharField(max_length=64)     # base64 PBKDF2 salt
    kdf_iterations = models.PositiveIntegerField(default=210_000)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Sync key for {self.user.email}"


class SyncedMessage(models.Model):
    """
    One encrypted chat message. `client_id` is a UUID the browser assigns
    when the message is first created locally, so any device can push or
    pull without creating duplicates or needing server-assigned IDs to
    round-trip back into IndexedDB.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="assistant_synced_messages"
    )
    client_id = models.CharField(max_length=64)
    ciphertext = models.TextField()        # base64 AES-GCM ciphertext
    iv = models.CharField(max_length=64)   # base64 IV, unique per message
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ["user", "client_id"]
        ordering = ["created_at"]

    def __str__(self):
        return f"{self.user.email} — message {self.client_id}"


class Memory(models.Model):
    """Something the user told Aurora to keep in mind across chats (payday,
    salary, goals, which accounts are theirs). Only ever saved from the
    user's own words; shown to Aurora at the start of every chat."""
    KINDS = [("fact", "Fact"), ("goal", "Goal"), ("matters", "What matters to them"), ("worry", "Worry"),
             ("decision", "Decision"), ("preference", "Preference")]
    user       = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="assistant_memories")
    text       = models.CharField(max_length=600)
    kind       = models.CharField(max_length=10, choices=KINDS, default="fact")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]

    def __str__(self):
        return f"{self.user.email}: {self.text[:40]}"


class AskedQuestion(models.Model):
    """A short question the user has asked Aurora (not the answer), counted so
    the ones they ask often can be offered as quick questions. `instant` means
    quick answers handled it (no AI). Only the user's own typed question is kept."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="asked_questions")
    key = models.CharField(max_length=200)          # lowercased, punctuation and spacing tidied
    text = models.CharField(max_length=200)         # as the user last typed it
    count = models.PositiveIntegerField(default=1)
    instant = models.BooleanField(default=False)
    hidden = models.BooleanField(default=False)     # removed from quick questions by the user
    last_asked = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ["user", "key"]
        ordering = ["-count", "-last_asked"]


class ChatStop(models.Model):
    """The user pressed Stop on a reply that's still being worked out. The
    chat loop checks for its request id before each step and stops there,
    before doing anything else. Rows are deleted once seen or after a day."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="chat_stops")
    request_id = models.CharField(max_length=40)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["user", "request_id"])]


class SuggestionPrefs(models.Model):
    """The Suggestions page: the user's own target percentages (null = Glacier's), and
    Aurora's latest summary, kept so it's written once a day rather than on every visit."""
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="suggestion_prefs")
    targets = models.JSONField(null=True, blank=True)            # {"bills": 50, "debt": 25, ...}
    summary = models.TextField(blank=True, default="")
    summary_at = models.DateTimeField(null=True, blank=True)
    tries_on = models.DateField(null=True, blank=True)           # the day `tries` counts AI requests for
    tries = models.PositiveSmallIntegerField(default=0)


class SuggestionMark(models.Model):
    """A suggestion the user marked Done or Not now: hidden for the rest of that month."""
    STATES = [("done", "Done"), ("later", "Not now")]
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="suggestion_marks")
    month = models.CharField(max_length=7)                       # 2026-12
    key = models.CharField(max_length=255)
    title = models.CharField(max_length=300)
    state = models.CharField(max_length=5, choices=STATES)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ["user", "month", "key"]
        ordering = ["created_at"]
