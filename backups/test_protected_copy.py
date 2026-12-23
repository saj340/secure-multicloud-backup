"""
Tests for the protected-copy request (Task 60, Stage 2, steps 2.1): the ProtectedCopy model and
the API that records a user's request for a locked extra copy when a file version starts.
Nothing here uploads the copy itself; that is the next step. Uses moto, no cloud account.
"""

import tempfile
from unittest import mock

from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from accounts.models import User
from providers.manager import connect_provider, disconnect_provider
from providers.models import CloudProvider
from providers.test_object_lock import LockBuckets
from providers.test_s3 import MotoServerMixin

from .manager import create_backup_job, start_file_version
from .models import FileVersion, ProtectedCopy

S3_COMPATIBLE = CloudProvider.ProviderType.S3_COMPATIBLE
NOT_LOCKABLE = {"provider_id": ["Choose a connected provider whose bucket has Object Lock enabled."]}


@override_settings(ALLOW_PRIVATE_S3_ENDPOINTS=True, ALLOW_LOCAL_FOLDER_PROVIDERS=True)
class ProtectedCopyRequestTests(LockBuckets, MotoServerMixin, TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="owner@example.com", password="irrelevant-pass-1")
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.locking = self.connect(self.user, self.new_lock_bucket(), "locking")
        self.job = create_backup_job(self.user, "docs", ["C:/docs/a.txt"])
        self.file = self.job.files.get()

    def connect(self, user, bucket, name):
        return connect_provider(user, S3_COMPATIBLE, name, self.credentials(bucket))

    def request(self, **protection):
        """Start a version asking for a protected copy; any key can be overridden or removed."""
        body = {
            "provider_id": self.locking.id,
            "retention_days": 7,
            "acknowledged": True,
            **protection,
        }
        body = {key: value for key, value in body.items() if value is not ...}
        return self.client.post(
            reverse("backups:version-create", args=[self.file.id]),
            {"original_filename": "a.txt", "original_size": 10, "protection": body},
            format="json",
        )

    def assert_refused_and_nothing_created(self, response, expected_field=None):
        self.assertEqual(response.status_code, 400, response.content)
        if expected_field:
            self.assertIn(expected_field, response.data["protection"])
        self.assertFalse(FileVersion.objects.exists())
        self.assertFalse(ProtectedCopy.objects.exists())

    # -------------------------------------------------- the normal backup

    def test_a_version_without_the_option_is_exactly_as_before(self):
        response = self.client.post(
            reverse("backups:version-create", args=[self.file.id]),
            {"original_filename": "a.txt", "original_size": 10},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertIsNone(response.data["version"]["protected_copy"])
        self.assertTrue(response.data["data_key"])
        self.assertFalse(ProtectedCopy.objects.exists())

    def test_an_explicit_null_means_no_protected_copy(self):
        response = self.client.post(
            reverse("backups:version-create", args=[self.file.id]),
            {"original_filename": "a.txt", "original_size": 10, "protection": None},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertFalse(ProtectedCopy.objects.exists())

    # ------------------------------------------------ a valid request

    def test_a_valid_request_records_a_pending_copy_and_still_issues_the_key(self):
        response = self.request(retention_days=30)

        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(response.data["data_key"])
        copy = ProtectedCopy.objects.get()
        self.assertEqual(copy.file_version_id, response.data["version"]["id"])
        self.assertEqual(copy.provider, self.locking)
        self.assertEqual(copy.status, ProtectedCopy.Status.PENDING)
        self.assertEqual(copy.mode, "GOVERNANCE")
        self.assertEqual(copy.retention_days, 30)
        self.assertIsNone(copy.retain_until)  # only the provider's confirmation may set a date

    def test_the_response_describes_the_copy_without_internal_details(self):
        copy_info = self.request(retention_days=30).data["version"]["protected_copy"]

        self.assertEqual(
            copy_info,
            {
                "status": "pending",
                "mode": "GOVERNANCE",
                "retention_days": 30,
                "retain_until": None,
                "provider_id": self.locking.id,
                "provider_name": "locking",
                "verified_at": None,
                "error_message": "",
            },
        )

    def test_the_shortest_and_longest_retentions_are_accepted(self):
        self.assertEqual(self.request(retention_days=1).status_code, 201)
        self.assertEqual(self.request(retention_days=3000).status_code, 201)

    def test_each_version_has_its_own_copy_and_the_job_detail_shows_them(self):
        first = self.request(retention_days=3).data["version"]["id"]
        plain = self.client.post(
            reverse("backups:version-create", args=[self.file.id]),
            {"original_filename": "a.txt", "original_size": 10},
            format="json",
        ).data["version"]["id"]

        detail = self.client.get(reverse("backups:job-detail", args=[self.job.id])).data
        versions = {v["id"]: v for v in detail["files"][0]["versions"]}
        self.assertEqual(versions[first]["protected_copy"]["retention_days"], 3)
        self.assertIsNone(versions[plain]["protected_copy"])

    def test_remote_details_never_reach_the_client(self):
        response = self.request()
        ProtectedCopy.objects.update(remote_path="u1/secret/path.bin", remote_version_id="vid-123")

        detail = self.client.get(reverse("backups:job-detail", args=[self.job.id]))
        self.assertNotIn("u1/secret/path.bin", detail.content.decode())
        self.assertNotIn("vid-123", detail.content.decode())
        self.assertNotIn("remote", str(response.data["version"]["protected_copy"]))

    # ------------------------------------------ the acknowledgement

    def test_the_acknowledgement_is_required_by_the_server(self):
        for value in (False, ...):  # false, or missing altogether
            with self.subTest(acknowledged=value):
                self.assert_refused_and_nothing_created(
                    self.request(acknowledged=value), "acknowledged"
                )

    def test_a_stringly_or_numeric_yes_does_not_count_as_an_acknowledgement_of_nothing(self):
        # "false"/0 must be a refusal, never silently turned into consent.
        for value in ("false", 0, "no", None):
            with self.subTest(acknowledged=value):
                self.assert_refused_and_nothing_created(self.request(acknowledged=value))

    # --------------------------------------------- the retention period

    def test_retention_outside_one_to_3000_whole_days_is_refused(self):
        for days in (0, -5, 3001, 1.5, "soon", None, ...):
            with self.subTest(retention_days=days):
                self.assert_refused_and_nothing_created(
                    self.request(retention_days=days), "retention_days"
                )

    # ------------------------------------------------- the provider

    def test_a_bucket_without_object_lock_is_refused(self):
        plain = self.connect(self.user, self.new_bucket(), "plain")
        self.assert_refused_and_nothing_created(self.request(provider_id=plain.id), "provider_id")

    def test_a_local_folder_provider_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            local = connect_provider(self.user, "local_folder", "disk", {"path": folder})
            self.assert_refused_and_nothing_created(self.request(provider_id=local.id), "provider_id")

    def test_a_disconnected_provider_is_refused(self):
        disconnect_provider(self.locking)
        self.assert_refused_and_nothing_created(self.request(), "provider_id")

    def test_a_disconnected_provider_is_refused_even_if_the_lock_check_were_to_say_yes(self):
        # Two independent rules: no credentials means no lock check can succeed, and the
        # request itself also refuses a disconnected provider.
        disconnect_provider(self.locking)
        with mock.patch("backups.serializers.supports_object_lock", return_value=True):
            self.assert_refused_and_nothing_created(self.request(), "provider_id")

    def test_the_copy_is_recorded_for_the_provider_the_user_chose(self):
        second = self.connect(self.user, self.new_lock_bucket(), "second")
        self.assertLess(self.locking.id, second.id)  # the choice is not just "the first one"

        self.assertEqual(self.request(provider_id=second.id).status_code, 201)

        self.assertEqual(ProtectedCopy.objects.get().provider, second)

    def test_a_provider_that_cannot_be_asked_is_refused_not_assumed(self):
        with mock.patch("backups.serializers.supports_object_lock", return_value=False):
            self.assert_refused_and_nothing_created(self.request(), "provider_id")

    def test_another_users_provider_and_a_missing_one_get_the_same_answer(self):
        stranger = User.objects.create_user(email="other@example.com", password="irrelevant-pass-1")
        theirs = self.connect(stranger, self.new_lock_bucket(), "theirs")

        other_users = self.request(provider_id=theirs.id)
        missing = self.request(provider_id=999_999)

        self.assert_refused_and_nothing_created(other_users, "provider_id")
        self.assertEqual(other_users.data, missing.data)
        self.assertEqual(other_users.data["protection"]["provider_id"], NOT_LOCKABLE["provider_id"])

    def test_the_provider_is_required(self):
        self.assert_refused_and_nothing_created(self.request(provider_id=...), "provider_id")

    # ----------------------------------------------------- the model

    def test_a_version_can_have_only_one_protected_copy(self):
        version, _ = start_file_version(
            self.file, "a.txt", 10, {"provider": self.locking, "retention_days": 2}
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            ProtectedCopy.objects.create(file_version=version, provider=self.locking, retention_days=2)

    def test_a_failure_recording_the_copy_leaves_no_half_made_version(self):
        with mock.patch.object(ProtectedCopy.objects, "create", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                start_file_version(
                    self.file, "a.txt", 10, {"provider": self.locking, "retention_days": 2}
                )
        self.assertFalse(FileVersion.objects.exists())

    def test_deleting_the_version_deletes_its_copy_record(self):
        version, _ = start_file_version(
            self.file, "a.txt", 10, {"provider": self.locking, "retention_days": 2}
        )
        version.delete()
        self.assertFalse(ProtectedCopy.objects.exists())


@override_settings(ALLOW_PRIVATE_S3_ENDPOINTS=True)
class ProviderObjectLockEndpointTests(LockBuckets, MotoServerMixin, TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="owner@example.com", password="irrelevant-pass-1")
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def provider(self, bucket, user=None):
        return connect_provider(user or self.user, S3_COMPATIBLE, "p", self.credentials(bucket))

    def ask(self, provider, client=None):
        return (client or self.client).get(reverse("providers:object-lock", args=[provider.id]))

    def test_a_bucket_with_object_lock_is_reported_supported(self):
        response = self.ask(self.provider(self.new_lock_bucket()))
        self.assertEqual((response.status_code, response.data), (200, {"supported": True}))

    def test_a_bucket_without_it_is_reported_not_supported(self):
        response = self.ask(self.provider(self.new_bucket()))
        self.assertEqual((response.status_code, response.data), (200, {"supported": False}))

    def test_another_users_provider_is_a_404(self):
        stranger = User.objects.create_user(email="other@example.com", password="irrelevant-pass-1")
        theirs = self.provider(self.new_lock_bucket(), stranger)
        self.assertEqual(self.ask(theirs).status_code, 404)

    def test_it_requires_a_login(self):
        provider = self.provider(self.new_lock_bucket())
        self.assertIn(self.ask(provider, APIClient()).status_code, (401, 403))
