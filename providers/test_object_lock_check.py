"""
Tests for tools/check_object_lock.py, the script that will be run against a real bucket (step 1.3).
It is checked here against the local S3 server so that on the day it meets a real cloud, any
surprise comes from the cloud and not from the script.
"""

from unittest import mock

from django.test import SimpleTestCase

from tools.check_object_lock import FAIL, INFO, PASS, run_checks

from .adapters.base import ProviderUnavailableError
from .adapters.s3 import S3Adapter
from .test_object_lock import LockBuckets, client_error
from .test_s3 import MotoServerMixin


class CheckScriptTests(LockBuckets, MotoServerMixin, SimpleTestCase):
    def adapter(self, bucket):
        return S3Adapter(bucket, "test", "test", endpoint_url=self.endpoint)

    def run_quietly(self, adapter):
        return run_checks(adapter, say=lambda _text: None)

    def statuses(self, results):
        return {what: status for status, what, _detail in results}

    def test_against_a_working_object_lock_bucket_every_required_check_passes(self):
        bucket = self.new_lock_bucket()
        results = self.run_quietly(self.adapter(bucket))

        self.assertEqual([r for r in results if r[0] == FAIL], [])
        statuses = self.statuses(results)
        self.assertEqual(statuses["Deleting the locked version is REFUSED"], PASS)
        self.assertEqual(
            statuses["Delete by name hides the file but the locked version survives"], PASS
        )
        self.assertEqual(
            statuses["Cleanup with bypass-governance: the test folder is empty again"], PASS
        )

    def test_it_leaves_nothing_behind_and_touches_nothing_else(self):
        bucket = self.new_lock_bucket()
        self.admin.put_object(Bucket=bucket, Key="someone-elses-file.bin", Body=b"keep me")

        self.run_quietly(self.adapter(bucket))

        versions = self.versions(bucket)
        self.assertEqual([key for key, _v, _m in versions], ["someone-elses-file.bin"])

    def test_a_bucket_without_object_lock_is_reported_and_nothing_is_uploaded(self):
        bucket = self.new_bucket()
        results = self.run_quietly(self.adapter(bucket))

        self.assertEqual(results[-1][0], FAIL)
        self.assertIn("Object Lock is enabled", results[-1][1])
        self.assertEqual(self.versions(bucket), [])

    def test_a_key_without_retention_rights_fails_clearly_and_cleans_up(self):
        bucket = self.new_lock_bucket()
        adapter = self.adapter(bucket)
        with mock.patch.object(
            adapter._client, "put_object_retention", side_effect=client_error("AccessDenied")
        ):
            results = self.run_quietly(adapter)

        failed = [r for r in results if r[0] == FAIL]
        self.assertEqual(len(failed), 1)
        self.assertIn("retention permission", failed[0][2])
        self.assertEqual(self.versions(bucket), [])

    def test_a_provider_that_does_not_enforce_the_lock_is_a_failure(self):
        bucket = self.new_lock_bucket()
        adapter = self.adapter(bucket)
        original = adapter.delete_version

        def allow_everything(path, version_id, bypass_governance=False):
            return original(path, version_id, bypass_governance=True)  # a lock that stops nothing

        with mock.patch.object(adapter, "delete_version", side_effect=allow_everything):
            results = self.run_quietly(adapter)

        self.assertIn("Deleting the locked version was ALLOWED", self.statuses(results))
        self.assertEqual(self.statuses(results)["Deleting the locked version was ALLOWED"], FAIL)

    def test_a_key_that_cannot_bypass_governance_is_told_the_files_remain(self):
        bucket = self.new_lock_bucket()
        adapter = self.adapter(bucket)
        original = adapter.delete_version

        def no_bypass(path, version_id, bypass_governance=False):
            return original(path, version_id, bypass_governance=False)

        with mock.patch.object(adapter, "delete_version", side_effect=no_bypass):
            results = self.run_quietly(adapter)

        cleanup = [r for r in results if r[1].startswith("Cleanup")][0]
        self.assertEqual(cleanup[0], FAIL)
        self.assertIn("1 day", cleanup[2])
        self.assertIn("bypass-governance", cleanup[2])

    def test_cleanup_is_judged_on_its_own_folder_not_on_other_peoples_files(self):
        bucket = self.new_lock_bucket()
        self.admin.put_object(Bucket=bucket, Key="someone-elses-file.bin", Body=b"keep me")
        results = self.run_quietly(self.adapter(bucket))
        self.assertEqual(
            self.statuses(results)["Cleanup with bypass-governance: the test folder is empty again"],
            PASS,
        )

    def wrong_bytes_on_call(self, adapter, call_number):
        """download_version returns the wrong bytes on the given call, the real bytes otherwise."""
        original, calls = adapter.download_version, []

        def sometimes_wrong(path, version_id):
            calls.append(version_id)
            data = original(path, version_id)
            return b"not what was stored" if len(calls) == call_number else data

        return mock.patch.object(adapter, "download_version", side_effect=sometimes_wrong)

    def test_wrong_bytes_when_reading_the_locked_version_back_are_a_failure(self):
        adapter = self.adapter(self.new_lock_bucket())
        with self.wrong_bytes_on_call(adapter, 1):
            results = self.run_quietly(adapter)
        self.assertEqual(
            self.statuses(results)["Locked version reads back by its id, identical bytes"], FAIL
        )

    def test_a_locked_version_that_is_gone_after_a_delete_by_name_is_a_failure(self):
        adapter = self.adapter(self.new_lock_bucket())
        with self.wrong_bytes_on_call(adapter, 2):
            results = self.run_quietly(adapter)
        what = "Delete by name hides the file but the locked version survives"
        self.assertEqual(self.statuses(results)[what], FAIL)
        self.assertIn("NOT readable", [r for r in results if r[1] == what][0][2])

    def test_an_unreadable_locked_version_after_a_delete_by_name_is_a_failure_with_the_reason(self):
        adapter = self.adapter(self.new_lock_bucket())
        original = adapter.download_version
        calls = []

        def second_call_fails(path, version_id):
            calls.append(1)
            if len(calls) == 2:
                raise ProviderUnavailableError("provider hid the version")
            return original(path, version_id)

        with mock.patch.object(adapter, "download_version", side_effect=second_call_fails):
            results = self.run_quietly(adapter)

        what = "Delete by name hides the file but the locked version survives"
        status, _what, detail = [r for r in results if r[1] == what][0]
        self.assertEqual(status, FAIL)
        self.assertIn("provider hid the version", detail)

    def test_it_reports_whether_head_alone_shows_the_lock(self):
        results = self.run_quietly(self.adapter(self.new_lock_bucket()))
        head = [r for r in results if r[1].startswith("HEAD request")][0]
        self.assertEqual(head[0], INFO)
        self.assertIn("yes", head[2])  # moto's HEAD includes the lock fields

    def test_the_secret_is_never_printed(self):
        printed = []
        adapter = S3Adapter(
            self.new_lock_bucket(), "KEYID-DISTINCT-4471", "SECRET-DISTINCT-98765", endpoint_url=self.endpoint
        )
        run_checks(adapter, say=printed.append)
        everything = " ".join(printed)
        self.assertTrue(printed)
        self.assertNotIn("SECRET-DISTINCT-98765", everything)
        self.assertNotIn("KEYID-DISTINCT-4471", everything)
