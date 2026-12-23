"""
Tests for Object Lock support (Task 59, Stage 1), against moto's local S3 server. No cloud
account is involved. moto cannot answer GetObjectRetention (it returns an internal error for
every request), so the fallback to that call is tested with the client's reply replaced.
"""

import datetime as dt
import os
import tempfile
import uuid
from unittest import mock

from botocore.exceptions import ClientError
from django.test import SimpleTestCase, TestCase, override_settings

from accounts.models import User

from .adapters.base import (
    LOCK_MODE,
    LockedObject,
    LockStatus,
    ObjectLockAdapter,
    ObjectLockedError,
    ObjectLockError,
    ObjectLockNotEnabledError,
    ObjectLockPermissionError,
    ObjectNotFoundError,
    ProviderUnavailableError,
    StorageAdapter,
)
from .adapters.local import LocalFolderAdapter
from .adapters.s3 import S3Adapter
from .manager import connect_provider, disconnect_provider, set_credentials, supports_object_lock
from .models import CloudProvider
from .test_s3 import MotoServerMixin

PATH = "u1/job1/file1/v1/protected.bin"
S3_COMPATIBLE = CloudProvider.ProviderType.S3_COMPATIBLE
LOCAL = CloudProvider.ProviderType.LOCAL_FOLDER


def client_error(code, operation="Operation"):
    return ClientError({"Error": {"Code": code, "Message": "simulated"}}, operation)


class LockBuckets:
    """Helpers for making buckets with and without Object Lock on the test server."""

    def new_lock_bucket(self):
        name = f"lock-{uuid.uuid4().hex[:12]}"
        self.admin.create_bucket(Bucket=name, ObjectLockEnabledForBucket=True)
        return name

    def new_versioned_bucket_without_lock(self):
        name = self.new_bucket()
        self.admin.put_bucket_versioning(Bucket=name, VersioningConfiguration={"Status": "Enabled"})
        return name

    def versions(self, bucket):
        """Every stored version and delete marker, as (key, version id, is_marker)."""
        listing = self.admin.list_object_versions(Bucket=bucket)
        found = [(v["Key"], v["VersionId"], False) for v in listing.get("Versions", [])]
        return found + [(m["Key"], m["VersionId"], True) for m in listing.get("DeleteMarkers", [])]


class ObjectLockAdapterTests(LockBuckets, MotoServerMixin, SimpleTestCase):
    def setUp(self):
        self.bucket = self.new_lock_bucket()
        self.adapter = S3Adapter(self.bucket, "test", "test", endpoint_url=self.endpoint)

    # ----------------------------------------------------------- what it is

    def test_the_s3_adapter_can_lock_and_the_local_folder_cannot(self):
        self.assertIsInstance(self.adapter, ObjectLockAdapter)
        self.assertIsInstance(self.adapter, StorageAdapter)  # still an ordinary adapter too
        with tempfile.TemporaryDirectory() as folder:
            self.assertNotIsInstance(LocalFolderAdapter(folder), ObjectLockAdapter)

    # ------------------------------------------------------- is it enabled?

    def test_a_bucket_created_with_object_lock_reports_it_enabled(self):
        self.assertTrue(self.adapter.object_lock_enabled())

    def test_a_bucket_created_without_object_lock_reports_it_not_enabled(self):
        plain = S3Adapter(self.new_bucket(), "test", "test", endpoint_url=self.endpoint)
        self.assertFalse(plain.object_lock_enabled())

    def test_a_key_that_may_not_read_the_setting_is_a_permission_error_not_a_no(self):
        with mock.patch.object(
            self.adapter._client, "get_object_lock_configuration", side_effect=client_error("AccessDenied")
        ):
            with self.assertRaises(ObjectLockPermissionError):
                self.adapter.object_lock_enabled()

    def test_an_unreachable_provider_is_unavailable_not_a_no(self):
        nowhere = S3Adapter("b", "test", "test", endpoint_url="http://127.0.0.1:1", max_attempts=1)
        with self.assertRaises(ProviderUnavailableError):
            nowhere.object_lock_enabled()

    # --------------------------------------------------------- locked upload

    def test_a_locked_upload_stores_the_data_and_returns_the_confirmed_lock(self):
        data = os.urandom(50_000)
        before = dt.datetime.now(dt.timezone.utc)

        result = self.adapter.upload_locked(PATH, data, retention_days=3)

        self.assertIsInstance(result, LockedObject)
        self.assertEqual(result.mode, LOCK_MODE)
        self.assertEqual(self.adapter.download(PATH), data)
        expected = before + dt.timedelta(days=3)
        self.assertLess(abs((result.retain_until - expected).total_seconds()), 10)
        self.assertEqual(result.retain_until.utcoffset(), dt.timedelta(0))  # timezone-aware, UTC
        self.assertEqual(self.versions(self.bucket), [(PATH, result.version_id, False)])

    def test_what_the_adapter_returns_is_what_the_provider_reports(self):
        result = self.adapter.upload_locked(PATH, b"data", retention_days=1)
        self.assertEqual(
            self.adapter.lock_status(PATH, result.version_id),
            LockStatus(result.mode, result.retain_until),
        )

    def test_the_shortest_and_longest_allowed_retentions_are_accepted(self):
        self.adapter.upload_locked("min.bin", b"x", retention_days=1)
        self.adapter.upload_locked("max.bin", b"x", retention_days=3000)

    def test_retention_outside_one_to_3000_whole_days_is_refused_and_uploads_nothing(self):
        for days in (0, -1, 3001, 1.5, "7", True, None):
            with self.subTest(days=days):
                with self.assertRaises(ValueError):
                    self.adapter.upload_locked(PATH, b"data", retention_days=days)
        self.assertEqual(self.versions(self.bucket), [])

    def test_paths_must_be_relative_like_everywhere_else(self):
        for call in (
            lambda: self.adapter.upload_locked("/abs.bin", b"x", 1),
            lambda: self.adapter.lock_status("/abs.bin"),
            lambda: self.adapter.delete_version("/abs.bin", "v1"),
        ):
            with self.assertRaises(ValueError):
                call()
        # A bad path must be refused before anything is uploaded, not after.
        self.assertEqual(self.versions(self.bucket), [])

    # ----------------------------------------------- when locking is impossible

    def test_a_bucket_that_does_not_version_cannot_lock_and_nothing_is_left_behind(self):
        unversioned = S3Adapter(self.new_bucket(), "test", "test", endpoint_url=self.endpoint)
        with self.assertRaises(ObjectLockNotEnabledError):
            unversioned.upload_locked(PATH, b"data", retention_days=1)
        self.assertFalse(unversioned.exists(PATH))

    def test_a_versioned_bucket_without_object_lock_cannot_lock_and_nothing_is_left_behind(self):
        bucket = self.new_versioned_bucket_without_lock()
        adapter = S3Adapter(bucket, "test", "test", endpoint_url=self.endpoint)
        with self.assertRaises(ObjectLockNotEnabledError):
            adapter.upload_locked(PATH, b"data", retention_days=1)
        self.assertEqual(self.versions(bucket), [])

    def test_a_key_that_may_not_set_retention_is_refused_and_the_unlocked_upload_removed(self):
        with mock.patch.object(
            self.adapter._client, "put_object_retention", side_effect=client_error("AccessDenied")
        ):
            with self.assertRaises(ObjectLockPermissionError):
                self.adapter.upload_locked(PATH, b"data", retention_days=1)
        self.assertEqual(self.versions(self.bucket), [])

    def test_any_other_failure_while_locking_also_removes_the_unlocked_upload(self):
        with mock.patch.object(
            self.adapter._client, "put_object_retention", side_effect=client_error("InternalError")
        ):
            with self.assertRaises(ProviderUnavailableError):
                self.adapter.upload_locked(PATH, b"data", retention_days=1)
        self.assertEqual(self.versions(self.bucket), [])

    # ------------------------------------- the provider must confirm the lock

    def test_a_lock_the_provider_silently_did_not_apply_is_not_claimed_and_the_copy_is_removed(self):
        # The provider accepts the retention request but does nothing, and then says the
        # version has no lock: exactly the case where "success" would be a lie.
        client = self.adapter._client
        with mock.patch.object(client, "put_object_retention", return_value={}), mock.patch.object(
            client, "get_object_retention", side_effect=client_error("NoSuchObjectLockConfiguration")
        ):
            with self.assertRaisesMessage(ObjectLockError, "did not apply"):
                self.adapter.upload_locked(PATH, b"data", retention_days=1)
        self.assertEqual(self.versions(self.bucket), [])

    def test_a_shorter_lock_than_requested_is_not_accepted(self):
        early = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)
        with mock.patch.object(self.adapter, "lock_status", return_value=LockStatus(LOCK_MODE, early)):
            with self.assertRaisesMessage(ObjectLockError, "different lock"):
                self.adapter.upload_locked(PATH, b"data", retention_days=5)

    def test_a_different_mode_than_requested_is_not_accepted(self):
        later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=30)
        with mock.patch.object(self.adapter, "lock_status", return_value=LockStatus("COMPLIANCE", later)):
            with self.assertRaisesMessage(ObjectLockError, "different lock"):
                self.adapter.upload_locked(PATH, b"data", retention_days=5)

    def test_a_mode_reported_without_a_date_is_not_accepted(self):
        with mock.patch.object(self.adapter, "lock_status", return_value=LockStatus(LOCK_MODE, None)):
            with self.assertRaises(ObjectLockError):
                self.adapter.upload_locked(PATH, b"data", retention_days=5)

    def test_a_lock_that_cannot_be_read_back_is_not_claimed(self):
        with mock.patch.object(self.adapter, "lock_status", side_effect=ObjectLockError("unreadable")):
            with self.assertRaises(ObjectLockError):
                self.adapter.upload_locked(PATH, b"data", retention_days=1)

    # --------------------------------------------------------- reading a lock

    def plain_version(self):
        """An object stored without any lock, in the lock-enabled bucket."""
        self.adapter.upload(PATH, b"plain")
        return self.versions(self.bucket)[0][1]

    def test_status_falls_back_to_the_retention_call_when_head_has_no_lock_fields(self):
        version = self.plain_version()
        reply = {"Retention": {"Mode": "GOVERNANCE", "RetainUntilDate": dt.datetime(2030, 1, 1)}}
        with mock.patch.object(self.adapter._client, "get_object_retention", return_value=reply):
            status = self.adapter.lock_status(PATH, version)
        self.assertEqual(status.mode, "GOVERNANCE")
        self.assertEqual(status.retain_until, dt.datetime(2030, 1, 1, tzinfo=dt.timezone.utc))

    def test_an_object_the_provider_says_has_no_lock_reports_not_locked(self):
        version = self.plain_version()
        with mock.patch.object(
            self.adapter._client, "get_object_retention", side_effect=client_error("NoSuchObjectLockConfiguration")
        ):
            self.assertEqual(self.adapter.lock_status(PATH, version), LockStatus(None, None))

    def test_a_failure_to_read_the_lock_is_never_taken_to_mean_not_locked(self):
        version = self.plain_version()
        with mock.patch.object(
            self.adapter._client, "get_object_retention", side_effect=client_error("InternalError")
        ):
            with self.assertRaises(ObjectLockError):
                self.adapter.lock_status(PATH, version)

    def test_a_key_that_may_not_read_retention_is_a_permission_error(self):
        version = self.plain_version()
        with mock.patch.object(
            self.adapter._client, "get_object_retention", side_effect=client_error("AccessDenied")
        ):
            with self.assertRaises(ObjectLockPermissionError):
                self.adapter.lock_status(PATH, version)

    def test_status_of_something_that_is_not_there_is_not_found(self):
        with self.assertRaises(ObjectNotFoundError):
            self.adapter.lock_status("missing.bin")

    # ------------------------------------------------- reading a specific version

    def test_a_specific_version_can_be_read_back_by_its_id(self):
        result = self.adapter.upload_locked(PATH, b"the locked bytes", retention_days=1)
        self.assertEqual(self.adapter.download_version(PATH, result.version_id), b"the locked bytes")

    def test_the_locked_version_is_still_readable_after_a_delete_by_name_and_after_overwrites(self):
        result = self.adapter.upload_locked(PATH, b"the locked bytes", retention_days=1)
        self.adapter.delete(PATH)  # a delete marker now hides it
        with self.assertRaises(ObjectNotFoundError):
            self.adapter.download(PATH)  # reading by name no longer finds it

        self.assertEqual(self.adapter.download_version(PATH, result.version_id), b"the locked bytes")

        self.adapter.upload(PATH, b"something newer")
        self.assertEqual(self.adapter.download_version(PATH, result.version_id), b"the locked bytes")

    def test_an_unknown_version_is_not_found(self):
        self.adapter.upload_locked(PATH, b"data", retention_days=1)
        with self.assertRaises(ObjectNotFoundError):
            self.adapter.download_version(PATH, "no-such-version")

    def test_a_download_that_fails_for_another_reason_is_a_provider_error(self):
        with mock.patch.object(
            self.adapter._client, "get_object", side_effect=client_error("InternalError")
        ):
            with self.assertRaises(ProviderUnavailableError):
                self.adapter.download_version(PATH, "v1")

    # ----------------------------------------------------- deleting and the lock

    def test_a_locked_version_cannot_be_deleted_and_stays_readable(self):
        result = self.adapter.upload_locked(PATH, b"precious", retention_days=1)

        with self.assertRaises(ObjectLockedError):
            self.adapter.delete_version(PATH, result.version_id)

        self.assertEqual(self.adapter.download(PATH), b"precious")
        self.assertEqual(self.adapter.lock_status(PATH, result.version_id).mode, LOCK_MODE)

    def test_deleting_by_name_hides_the_object_but_cannot_remove_the_locked_version(self):
        result = self.adapter.upload_locked(PATH, b"precious", retention_days=1)

        self.adapter.delete(PATH)  # an ordinary delete: in a versioned bucket it adds a marker

        self.assertFalse(self.adapter.exists(PATH))
        kept = self.admin.get_object(Bucket=self.bucket, Key=PATH, VersionId=result.version_id)
        self.assertEqual(kept["Body"].read(), b"precious")
        self.assertEqual(self.adapter.lock_status(PATH, result.version_id).mode, LOCK_MODE)

    def test_bypassing_governance_deletes_a_locked_version(self):
        result = self.adapter.upload_locked(PATH, b"test data", retention_days=1)

        self.adapter.delete_version(PATH, result.version_id, bypass_governance=True)

        self.assertEqual([v for v in self.versions(self.bucket) if not v[2]], [])

    def test_a_version_that_is_not_locked_deletes_normally(self):
        version = self.plain_version()
        self.adapter.delete_version(PATH, version)
        self.assertEqual(self.versions(self.bucket), [])

    def test_other_delete_failures_are_provider_errors_not_lock_errors(self):
        with mock.patch.object(
            self.adapter._client, "delete_object", side_effect=client_error("InternalError")
        ):
            with self.assertRaises(ProviderUnavailableError):
                self.adapter.delete_version(PATH, "v1")


@override_settings(ALLOW_PRIVATE_S3_ENDPOINTS=True)
class SupportsObjectLockTests(LockBuckets, MotoServerMixin, TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="lock@example.com", password="irrelevant-pass-1")

    def connect(self, bucket, name="remote"):
        return connect_provider(self.user, S3_COMPATIBLE, name, self.credentials(bucket))

    def test_a_provider_whose_bucket_has_object_lock_supports_it(self):
        self.assertTrue(supports_object_lock(self.connect(self.new_lock_bucket())))

    def test_a_provider_whose_bucket_has_no_object_lock_does_not(self):
        self.assertFalse(supports_object_lock(self.connect(self.new_bucket())))

    def test_a_provider_type_that_cannot_lock_does_not(self):
        with tempfile.TemporaryDirectory() as folder:
            provider = connect_provider(self.user, LOCAL, "disk", {"path": folder})
            self.assertFalse(supports_object_lock(provider))

    def test_a_disconnected_provider_does_not_and_does_not_raise(self):
        provider = self.connect(self.new_lock_bucket())
        disconnect_provider(provider)
        self.assertFalse(supports_object_lock(provider))

    def test_an_unreachable_provider_does_not_and_does_not_raise(self):
        provider = self.connect(self.new_lock_bucket())
        set_credentials(provider, self.credentials("b", endpoint_url="http://127.0.0.1:1"))
        provider.save()
        self.assertFalse(supports_object_lock(provider))

    def test_a_key_that_may_not_read_the_setting_counts_as_not_supported(self):
        provider = self.connect(self.new_lock_bucket())
        with mock.patch.object(
            S3Adapter, "object_lock_enabled", side_effect=ObjectLockPermissionError("no")
        ):
            self.assertFalse(supports_object_lock(provider))
