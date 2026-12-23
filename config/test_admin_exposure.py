"""
The Django admin has its own login page that knows nothing about our two-factor check or our
login rate limits (docs/SECURITY_REVIEW.md, finding F2). So it exists only in development.
"""

import os
import subprocess
import sys
from pathlib import Path

from cryptography.fernet import Fernet
from django.core.management.utils import get_random_secret_key
from django.test import SimpleTestCase

PROJECT_ROOT = Path(__file__).resolve().parent.parent

PROBE = """
from django.urls import Resolver404, resolve
found = {}
for path in ("/admin/", "/admin/login/", "/admin/accounts/user/", "/api/accounts/login/", "/api/providers/"):
    try:
        resolve(path)
        found[path] = True
    except Resolver404:
        found[path] = False
print("RESULT", found)
"""


def routes_in(**environment):
    """Which of the probe paths exist in a freshly started process with these settings."""
    result = subprocess.run(
        [sys.executable, "manage.py", "shell", "-c", PROBE],
        cwd=PROJECT_ROOT,
        env={
            **os.environ,
            "SECRET_KEY": get_random_secret_key(),
            "MASTER_KEK": Fernet.generate_key().decode(),
            "ALLOWED_HOSTS": "backup.example.com",
            **environment,
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    line = next(l for l in result.stdout.splitlines() if l.startswith("RESULT"))
    return eval(line.removeprefix("RESULT "))  # our own probe's output, a dict of path -> bool


class AdminOnlyInDevelopmentTests(SimpleTestCase):
    def test_in_production_there_is_no_admin_login_or_admin_page(self):
        found = routes_in(DEBUG="False")
        self.assertFalse(found["/admin/login/"])
        self.assertFalse(found["/admin/"])
        self.assertFalse(found["/admin/accounts/user/"])

    def test_in_production_the_api_is_still_served(self):
        # Guards the test above: removing the admin must not remove anything else.
        found = routes_in(DEBUG="False")
        self.assertTrue(found["/api/accounts/login/"])
        self.assertTrue(found["/api/providers/"])

    def test_in_development_the_admin_is_available(self):
        found = routes_in(DEBUG="True")
        self.assertTrue(found["/admin/login/"])
        self.assertTrue(found["/admin/"])

    def test_the_switch_follows_the_debug_setting(self):
        from . import settings as real_settings

        self.assertEqual(real_settings.ENABLE_ADMIN, real_settings.DEBUG)
