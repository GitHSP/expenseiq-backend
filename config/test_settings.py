"""
Settings for the tests only (manage.py test picks this; the live site never does).
Same as settings.py, plus what makes tests quicker:
  - a fast password hash: every test creates users, and the real one is slow on purpose;
  - a stand-in SECRET_KEY when there's no .env (GitHub's test run).
Run the tests 4 at a time with: python manage.py test --parallel 4
"""
import os

os.environ.setdefault("SECRET_KEY", "tests-only-not-a-real-secret")

from .settings import *  # noqa: E402,F401,F403

PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

# Aurora is admin-only on the live site for now (financial_planner/access.py);
# the tests use ordinary users with Aurora switched on, so the lock is off here.
AURORA_ADMIN_ONLY = False
