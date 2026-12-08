from datetime import date
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from expenses.models import Expense

from .access import email_settings
from .backup import send_backups
from .models import RecurringItem

SUNDAY = date(2026, 3, 15)


def run_daily(today):
    with mock.patch("financial_planner.weekly.timezone.localdate", return_value=today), \
         mock.patch("financial_planner.reminders.timezone.localdate", return_value=today), \
         mock.patch("financial_planner.management.commands.send_reminders.timezone.localdate", return_value=today):
        call_command("send_reminders", stdout=StringIO())


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class EmailPrefsTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.admin = User.objects.create_user(email="a@example.test", username="a", password="x-Test-12345", is_staff=True)
        self.friend = User.objects.create_user(email="f@example.test", username="f", password="x-Test-12345")
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

    def set(self, user, emails):
        r = self.client.patch(f"/api/fp/admin/users/{user.id}/", {"emails": emails}, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        return r.data

    def test_everything_is_on_until_switched_off_and_pages_are_left_alone(self):
        self.assertEqual(email_settings(self.friend),
                         {"reminders": True, "all_clear": True, "weekly": True, "evening": False, "backup": True})
        out = self.set(self.friend, {"all_clear": False, "evening": True})
        self.assertEqual((out["emails"]["all_clear"], out["emails"]["evening"]), (False, True))
        self.assertTrue(out["is_default"])                           # their pages weren't touched

    def test_switched_off_emails_dont_go(self):
        RecurringItem.objects.create(user=self.friend, label="Rent", amount=Decimal("900"), due_day=1, category="fixed_expense")
        RecurringItem.objects.create(user=self.admin, label="Rent", amount=Decimal("900"), due_day=1, category="fixed_expense")
        self.set(self.friend, {"all_clear": False})
        run_daily(date(2026, 3, 10))                                # nothing due: an all-clear day
        self.assertEqual([m.to for m in mail.outbox], [["a@example.test"]])

    def test_weekly_and_backup_follow_the_switches(self):
        for u in (self.admin, self.friend):
            Expense.objects.create(user=u, title="Lunch", amount=Decimal("40"), category="Food & Dining", date=date(2026, 3, 12))
        self.set(self.friend, {"weekly": False, "backup": False})
        run_daily(SUNDAY)
        weekly = [m.to for m in mail.outbox if "Your week" in m.subject]
        self.assertEqual(weekly, [["a@example.test"]])
        mail.outbox.clear()
        with mock.patch("financial_planner.backup.timezone.now") as now:
            from datetime import datetime, timezone as tz
            now.return_value = datetime(2026, 3, 15, 15, 0, tzinfo=tz.utc)
            self.assertEqual(send_backups(), 1)
        self.assertEqual(mail.outbox[0].to, ["a@example.test"])

    def test_only_admins_and_only_known_kinds(self):
        self.assertEqual(self.client.patch(f"/api/fp/admin/users/{self.friend.id}/", {"emails": {"spam": False}},
                                           format="json").status_code, 400)
        c = APIClient()
        c.force_authenticate(self.friend)
        self.assertEqual(c.patch(f"/api/fp/admin/users/{self.friend.id}/", {"emails": {"weekly": False}},
                                 format="json").status_code, 403)
