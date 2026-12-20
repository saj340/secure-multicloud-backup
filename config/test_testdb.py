import threading

import requests
from django.db import connection
from django.test import LiveServerTestCase

from accounts.models import User

PASSWORD = "CorrectHorseBatteryStaple9"


class TestDatabaseTests(LiveServerTestCase):
    """
    The GUI tests talk to a live server running in other threads. With Django's default in-memory
    SQLite those threads share one connection, so overlapping requests corrupt each other (a token
    that was just created disappears, or requests fail with 500). See config/testrunner.py.
    """

    def test_the_test_database_is_a_real_file_not_a_shared_in_memory_one(self):
        name = str(connection.settings_dict["NAME"])
        self.assertTrue(name.endswith(".sqlite3"), name)
        self.assertNotIn("memory", name)

    def test_overlapping_requests_neither_fail_nor_lose_a_login_token(self):
        User.objects.create_user(email="overlap@example.com", password=PASSWORD)
        base = self.live_server_url.replace("localhost", "127.0.0.1") + "/api"
        login = {"email": "overlap@example.com", "password": PASSWORD}
        token = requests.post(f"{base}/accounts/login/", json=login, timeout=30).json()["token"]
        problems = []

        def reader():
            for _ in range(60):
                response = requests.get(
                    f"{base}/accounts/me/", headers={"Authorization": f"Token {token}"}, timeout=30
                )
                if response.status_code != 200:
                    problems.append((response.status_code, response.text[:80]))

        def failing_logins(n):
            # Failed logins go through the rate limiter, which uses transaction.atomic().
            for i in range(60):
                requests.post(
                    f"{base}/accounts/login/",
                    json={"email": f"nobody{n}-{i}@example.com", "password": "x"},
                    timeout=30,
                )

        threads = [threading.Thread(target=reader) for _ in range(6)]
        threads += [threading.Thread(target=failing_logins, args=(n,)) for n in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(problems, [])
