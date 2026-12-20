import shutil
import tempfile
from pathlib import Path

from django.db import connections
from django.test import override_settings
from django.test.runner import DiscoverRunner

FAST_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]


class FastPasswordTestRunner(DiscoverRunner):
    """
    Django's default password hashing is deliberately slow (roughly half a second
    per hash), and nearly every test creates a user or logs in. During tests only,
    use a fast hasher. Nothing here touches the real settings, and a test in
    config/test_hardening.py checks they keep Django's strong default.

    The test database is also a real (temporary) file instead of Django's default in-memory
    SQLite. The GUI tests run a live server in other threads, and with an in-memory database
    those threads all share one connection: when requests overlap, one request's transaction
    can roll back another's changes, so a login token just created could vanish ("Invalid
    token") or requests fail outright. That showed up as intermittent failures on a clean Linux
    machine; config/test_testdb.py reproduces it. With a file every thread has its own connection.
    """

    _db_dir = None

    def setup_test_environment(self, **kwargs):
        super().setup_test_environment(**kwargs)
        self._fast_hashers = override_settings(PASSWORD_HASHERS=FAST_HASHERS)
        self._fast_hashers.enable()

    def teardown_test_environment(self, **kwargs):
        self._fast_hashers.disable()
        super().teardown_test_environment(**kwargs)

    def setup_databases(self, **kwargs):
        self._db_dir = tempfile.mkdtemp(prefix="smcb-test-db-")
        for connection in connections.all():
            if connection.vendor == "sqlite":
                settings_dict = connection.settings_dict
                settings_dict["TEST"]["NAME"] = str(Path(self._db_dir) / f"{connection.alias}.sqlite3")
                settings_dict["OPTIONS"] = {
                    **settings_dict.get("OPTIONS", {}),
                    "timeout": 30,  # wait for another connection's write instead of failing
                    # Throwaway data: no need to fsync. WAL lets readers work during a write.
                    "init_command": "PRAGMA journal_mode=WAL; PRAGMA synchronous=OFF;",
                }
        return super().setup_databases(**kwargs)

    def teardown_databases(self, old_config, **kwargs):
        super().teardown_databases(old_config, **kwargs)
        if self._db_dir:
            shutil.rmtree(self._db_dir, ignore_errors=True)
            self._db_dir = None
