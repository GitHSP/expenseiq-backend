"""
The /admin/ sign-in, with the same protection as the app's: it locks after
repeated wrong passwords (one count shared with the app), and it needs the
two-factor code as well. Admins without two-factor turn it on in the app first.
"""
from django import forms
from django.contrib.admin.forms import AdminAuthenticationForm
from django.core.cache import cache
from django.core.exceptions import ValidationError

from . import two_factor

LOCKED = "Too many failed attempts. Try again in 15 minutes."
WRONG = "That email, password or code isn't right."
NEEDS_2FA = "Turn on two-factor login in Glacier first (Profile, Security), then sign in here."


class AdminLoginForm(AdminAuthenticationForm):
    code = forms.CharField(label="6-digit code", max_length=20, required=False,
                           widget=forms.TextInput(attrs={"autocomplete": "one-time-code"}))

    def clean(self):
        from .views import LOGIN_LOCKOUT_SECONDS, LOGIN_MAX_FAILURES, _lockout_key
        key = _lockout_key(self.cleaned_data.get("username") or "")
        if cache.get(key, 0) >= LOGIN_MAX_FAILURES:
            raise ValidationError(LOCKED, code="locked")
        try:
            data = super().clean()                       # the password, and that they're an admin
        except ValidationError:
            cache.add(key, 0, LOGIN_LOCKOUT_SECONDS)
            cache.incr(key)
            raise ValidationError(WRONG, code="invalid_login")
        user = self.get_user()
        if user is None:                                 # email or password left empty: the field says so
            return data
        if not two_factor.is_enabled(user):
            raise ValidationError(NEEDS_2FA, code="needs_2fa")
        if two_factor.is_locked(user):
            raise ValidationError(LOCKED, code="locked")
        ok, _ = two_factor.verify(user, self.cleaned_data.get("code"))
        if not ok:
            raise ValidationError(WRONG, code="invalid_login")
        cache.delete(key)
        return data
