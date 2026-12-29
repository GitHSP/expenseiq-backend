"""New accounts wait for an admin; /admin/ asks for the two-factor code and locks."""
from unittest import mock

import pyotp
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from rest_framework.test import APIClient

from . import signups, two_factor
from .models import SignupRequest

User = get_user_model()
PASSWORD = "Str0ng-Passphrase-41"
NEW = {"email": "new@example.test", "username": "newbie", "password": PASSWORD, "password2": PASSWORD}


class SignupApprovalTests(TestCase):
    def setUp(self):
        cache.clear()
        self.admin = User.objects.create_user(email="boss@example.test", username="boss", password=PASSWORD, is_staff=True)
        self.a = APIClient()
        self.a.force_authenticate(self.admin)

    def sign_up(self, **changes):
        return APIClient().post("/api/auth/register/", {**NEW, **changes}, format="json")

    def sign_in(self, password=PASSWORD):
        return APIClient().post("/api/auth/login/", {"email": NEW["email"], "password": password}, format="json")

    def test_a_new_account_gets_no_session_until_approved(self):
        res = self.sign_up()
        self.assertEqual(res.status_code, 201)
        self.assertTrue(res.data["waiting"])
        self.assertNotIn("access_token", res.data)
        self.assertEqual(mail.outbox[0].to, ["boss@example.test"])
        login = self.sign_in()
        self.assertEqual(login.status_code, 401)
        self.assertEqual(login.data["error"], signups.WAITING)
        self.assertEqual(self.sign_in("wrong-one").data["error"], "Invalid email or password")   # says nothing more

        waiting = self.a.get("/api/auth/signups/").data["waiting"]
        self.assertEqual([w["email"] for w in waiting], [NEW["email"]])
        res = self.a.post(f"/api/auth/signups/{waiting[0]['id']}/")
        self.assertEqual((res.status_code, res.data["waiting"]), (200, []))
        self.assertEqual(mail.outbox[-1].to, [NEW["email"]])
        self.assertIn("access_token", self.sign_in().data)

    def test_declining_removes_only_someone_waiting(self):
        self.sign_up()
        new = User.objects.get(email=NEW["email"])
        self.assertEqual(self.a.delete(f"/api/auth/signups/{new.id}/").status_code, 200)
        self.assertFalse(User.objects.filter(email=NEW["email"]).exists())
        old = User.objects.create_user(email="old@example.test", username="old", password=PASSWORD)
        off = User.objects.create_user(email="off@example.test", username="off", password=PASSWORD, is_active=False)
        for u in (old, off, self.admin):
            self.assertEqual(self.a.delete(f"/api/auth/signups/{u.id}/").status_code, 404)
            self.assertEqual(self.a.post(f"/api/auth/signups/{u.id}/").status_code, 404)
        self.assertEqual(User.objects.count(), 3)
        off.refresh_from_db()
        self.assertFalse(off.is_active)                          # approving can't switch a disabled account back on

    def test_only_admins_can_see_or_decide(self):
        self.sign_up()
        new = User.objects.get(email=NEW["email"])
        other = APIClient()
        other.force_authenticate(User.objects.create_user(email="o@example.test", username="o", password=PASSWORD))
        for c, code in ((other, 403), (APIClient(), 401)):
            self.assertEqual(c.get("/api/auth/signups/").status_code, code)
            self.assertEqual(c.post(f"/api/auth/signups/{new.id}/").status_code, code)
            self.assertEqual(c.delete(f"/api/auth/signups/{new.id}/").status_code, code)

    def test_no_reset_email_while_waiting(self):
        self.sign_up()
        mail.outbox.clear()
        APIClient().post("/api/auth/forgot-password/", {"email": NEW["email"]}, format="json")
        self.assertEqual(mail.outbox, [])

    def test_the_list_has_a_limit_and_mail_trouble_is_harmless(self):
        with mock.patch.object(signups, "send_mail", side_effect=OSError):
            self.assertEqual(self.sign_up().status_code, 201)
        with mock.patch.object(signups, "MAX_WAITING", 1):
            self.assertEqual(self.sign_up(email="two@example.test", username="two").status_code, 429)
        self.assertEqual(SignupRequest.objects.count(), 1)


@override_settings(SESSION_COOKIE_SECURE=False, CSRF_COOKIE_SECURE=False)
class AdminLoginTests(TestCase):
    def setUp(self):
        cache.clear()
        self.admin = User.objects.create_superuser(email="boss@example.test", username="boss", password=PASSWORD)

    def turn_on_2fa(self):
        secret = two_factor.start_setup(self.admin)["secret"].replace(" ", "")
        tf = self.admin.two_factor
        tf.enabled = True
        tf.save()
        return pyotp.TOTP(secret)

    def sign_in(self, password=PASSWORD, code="", email="boss@example.test"):
        self.c = Client()
        return self.c.post("/admin/login/?next=/admin/", {"username": email, "password": password, "code": code, "next": "/admin/"})

    def signed_in(self):
        return self.c.get("/admin/").status_code == 200

    def test_the_page_asks_for_a_code(self):
        self.assertContains(Client().get("/admin/login/"), 'name="code"')

    def test_password_alone_is_not_enough(self):
        self.assertContains(self.sign_in(), "Turn on two-factor")            # not set up yet
        self.assertFalse(self.signed_in())
        totp = self.turn_on_2fa()
        for code in ("", "000000"):
            self.assertContains(self.sign_in(code=code), "right.")
            self.assertFalse(self.signed_in())
        self.assertEqual(self.sign_in(code=totp.now()).status_code, 302)
        self.assertTrue(self.signed_in())
        self.sign_in(code=totp.now())                                         # the same code again
        self.assertFalse(self.signed_in())

    def test_it_locks_after_wrong_passwords_with_the_apps_login(self):
        totp = self.turn_on_2fa()
        for _ in range(5):
            self.sign_in(password="wrong", email="Boss@example.test")
        self.assertContains(self.sign_in(code=totp.now()), "Too many failed attempts")
        self.assertFalse(self.signed_in())
        res = APIClient().post("/api/auth/login/", {"email": "boss@example.test", "password": PASSWORD}, format="json")
        self.assertEqual(res.status_code, 429)

    def test_non_admins_and_empty_forms_are_refused(self):
        User.objects.create_user(email="u@example.test", username="u", password=PASSWORD)
        self.assertContains(self.sign_in(email="u@example.test"), "right.")
        self.assertEqual(self.sign_in(password="").status_code, 200)
        self.assertEqual(self.sign_in(email="").status_code, 200)
