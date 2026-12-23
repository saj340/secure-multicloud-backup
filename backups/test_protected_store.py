"""
Tests for making the protected copy (Task 60, Stage 2, step 2.2): when the ciphertext arrives,
the server stores one locked copy at the chosen Object Lock provider, records it as protected
only after the provider confirms, and never lets a problem with the extra copy damage the
ordinary backup. Everything runs through the real API against moto, no cloud account.
"""

import datetime as dt
import tempfile
from pathlib import Path
from unittest import mock

from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from accounts.models import User
from monitoring.models import ActivityLog
from protection.crypto import decrypt_bytes, encrypt_bytes
from providers.adapters.base import LockedObject, ObjectLockPermissionError, ProviderUnavailableError
from providers.manager import connect_provider, disconnect_provider, set_credentials
from providers.models import CloudProvider
from providers.test_object_lock import LockBuckets
from providers.test_s3 import MotoServerMixin

from .manager import create_backup_job, store_protected_copy
from .models import FileVersion, ProtectedCopy

S3_COMPATIBLE = CloudProvider.ProviderType.S3_COMPATIBLE
OCTET_STREAM = "application/octet-stream"
PLAINTEXT = b"Quarterly report: SECRET-MARKER-98765. " * 100
UPLOAD_LOCKED = "providers.adapters.s3.S3Adapter.upload_locked"


@override_settings(ALLOW_PRIVATE_S3_ENDPOINTS=True, ALLOW_LOCAL_FOLDER_PROVIDERS=True)
class ProtectedCopyBase(LockBuckets, MotoServerMixin, TestCase):
    """Two ordinary providers plus an Object Lock one, and helpers that act like the client."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.user = User.objects.create_user(email="owner@example.com", password="irrelevant-pass-1")
        self.client = APIClient()
        self.client.force_authenticate(self.user)

        # Two ordinary providers plus the Object Lock one: the lock provider also holds one
        # piece of the normal backup, exactly as it would for a real user.
        self.locals = [
            connect_provider(
                self.user, "local_folder", f"disk{i}", {"path": self.folder(f"disk{i}")}
            )
            for i in range(2)
        ]
        self.bucket = self.new_lock_bucket()
        self.locking = connect_provider(
            self.user, S3_COMPATIBLE, "locking", self.credentials(self.bucket)
        )
        self.job = create_backup_job(self.user, "docs", ["C:/docs/a.txt", "C:/docs/b.txt"])
        self.file = self.job.files.order_by("id").first()

    def folder(self, name):
        path = Path(self._tmp.name) / name
        path.mkdir()
        return str(path)

    def backup(self, protect=True, days=5, file=None, plaintext=PLAINTEXT, between=None):
        """
        What the desktop client does: start a version, encrypt, upload the ciphertext.
        between() runs after the version is started and before the upload, to change the world
        in the gap where things really can change.
        """
        body = {"original_filename": "a.txt", "original_size": len(plaintext)}
        if protect:
            body["protection"] = {
                "provider_id": self.locking.id,
                "retention_days": days,
                "acknowledged": True,
            }
        started = self.client.post(
            reverse("backups:version-create", args=[(file or self.file).id]), body, format="json"
        )
        self.assertEqual(started.status_code, 201, started.content)
        key = started.data["data_key"].encode()
        ciphertext = encrypt_bytes(plaintext, key)
        if between:
            between()
        uploaded = self.client.put(
            reverse("backups:version-ciphertext", args=[started.data["version"]["id"]]),
            ciphertext,
            content_type=OCTET_STREAM,
        )
        return started.data["version"]["id"], ciphertext, key, uploaded

    def recover(self, version_id):
        started = self.client.post(
            reverse("backups:recovery-list"), {"version_id": version_id}, format="json"
        )
        self.assertEqual(started.status_code, 201, started.content)
        data = self.client.get(reverse("backups:recovery-ciphertext", args=[started.data["id"]]))
        key = self.client.get(reverse("backups:recovery-key", args=[started.data["id"]]))
        return decrypt_bytes(data.content, key.data["data_key"].encode())

    def stored_versions(self):
        return [v for v in self.versions(self.bucket) if not v[2]]

    def activity(self, action):
        return ActivityLog.objects.filter(user=self.user, action=action)



class ProtectedCopyStoreTests(ProtectedCopyBase):
    # -------------------------------------------------------- the happy path

    def test_the_copy_is_stored_locked_and_confirmed_by_the_provider(self):
        before = dt.datetime.now(dt.timezone.utc)
        version_id, ciphertext, _key, uploaded = self.backup(days=5)

        self.assertEqual(uploaded.status_code, 200, uploaded.content)
        self.assertEqual(uploaded.data["upload_status"], "completed")
        copy = ProtectedCopy.objects.get(file_version_id=version_id)
        self.assertEqual(copy.status, ProtectedCopy.Status.PROTECTED)
        self.assertEqual(copy.mode, "GOVERNANCE")
        self.assertEqual(copy.error_message, "")
        self.assertEqual(copy.size_bytes, len(ciphertext))
        self.assertIsNotNone(copy.verified_at)
        self.assertEqual(
            copy.remote_path, f"u{self.user.id}/job{self.job.id}/file{self.file.id}/v1/protected.bin"
        )
        expected = before + dt.timedelta(days=5)
        self.assertLess(abs((copy.retain_until - expected).total_seconds()), 15)

        # Independent proof, straight from the provider rather than from our own records:
        head = self.admin.head_object(
            Bucket=self.bucket, Key=copy.remote_path, VersionId=copy.remote_version_id
        )
        self.assertEqual(head["ObjectLockMode"], "GOVERNANCE")
        self.assertEqual(head["ObjectLockRetainUntilDate"], copy.retain_until)
        stored = self.admin.get_object(
            Bucket=self.bucket, Key=copy.remote_path, VersionId=copy.remote_version_id
        )["Body"].read()
        self.assertEqual(stored, ciphertext)  # the whole encrypted file, byte for byte
        self.assertNotIn(b"SECRET-MARKER", stored)

    def test_the_response_reports_the_confirmed_copy(self):
        _id, _ct, _key, uploaded = self.backup(days=2)
        info = uploaded.data["protected_copy"]
        self.assertEqual(info["status"], "protected")
        self.assertEqual(info["retention_days"], 2)
        self.assertEqual(info["provider_name"], "locking")
        self.assertIsNotNone(info["retain_until"])
        self.assertNotIn("remote", str(info))

    def test_the_locked_copy_cannot_be_deleted_before_the_retention_ends(self):
        self.backup(days=2)
        copy = ProtectedCopy.objects.get()
        from providers.adapters.s3 import S3Adapter
        from providers.adapters.base import ObjectLockedError

        adapter = S3Adapter(self.bucket, "test", "test", endpoint_url=self.endpoint)
        with self.assertRaises(ObjectLockedError):
            adapter.delete_version(copy.remote_path, copy.remote_version_id)
        self.assertEqual(
            self.admin.get_object(
                Bucket=self.bucket, Key=copy.remote_path, VersionId=copy.remote_version_id
            )["Body"].read()[:1],
            b"g",  # Fernet tokens start with "g": still there, still readable
        )

    def test_only_the_protected_copy_is_locked_not_the_ordinary_pieces(self):
        self.backup()

        keys = {key: version for key, version, _marker in self.stored_versions()}
        pieces = [key for key in keys if key.endswith(".bin") and "part" in key]
        self.assertEqual(len(pieces), 1)  # the lock provider holds one piece of the normal backup
        self.assertEqual(len([k for k in keys if k.endswith("protected.bin")]), 1)
        piece_head = self.admin.head_object(Bucket=self.bucket, Key=pieces[0])
        self.assertNotIn("ObjectLockMode", piece_head)

    def test_the_ordinary_backup_is_unchanged_and_still_recovers(self):
        version_id, _ct, _key, _up = self.backup()
        self.assertEqual(self.recover(version_id), PLAINTEXT)

    def test_recording_the_copy_is_in_the_activity_log(self):
        version_id, *_ = self.backup()
        entry = self.activity("protected_copy_created").get()
        self.assertEqual(entry.level, ActivityLog.Level.INFO)
        self.assertEqual(entry.metadata["version_id"], version_id)
        self.assertEqual(entry.metadata["provider_ids"], [self.locking.id])
        self.assertIn("locking", entry.description)
        self.assertFalse(self.activity("protected_copy_failed").exists())

    def test_without_the_option_nothing_is_locked_or_recorded(self):
        _id, _ct, _key, uploaded = self.backup(protect=False)

        self.assertEqual(uploaded.status_code, 200)
        self.assertIsNone(uploaded.data["protected_copy"])
        self.assertFalse(ProtectedCopy.objects.exists())
        self.assertFalse(any(k.endswith("protected.bin") for k, _v, _m in self.stored_versions()))

    def test_only_the_file_that_asked_for_a_copy_gets_one(self):
        second = self.job.files.order_by("id").last()
        self.backup(file=self.file)
        self.backup(file=second, protect=False)
        self.assertEqual(ProtectedCopy.objects.count(), 1)
        self.assertEqual(ProtectedCopy.objects.get().file_version.file_id, self.file.id)

    def test_what_is_stored_is_what_the_provider_reported(self):
        reported = LockedObject("provider-version-7", "GOVERNANCE", dt.datetime(2031, 5, 6, tzinfo=dt.timezone.utc))
        with mock.patch(UPLOAD_LOCKED, return_value=reported):
            self.backup()
        copy = ProtectedCopy.objects.get()
        self.assertEqual(copy.remote_version_id, "provider-version-7")
        self.assertEqual(copy.retain_until, reported.retain_until)

    # --------------------------------------------- when the copy cannot be made

    def assert_backup_fine_but_copy_failed(self, version_id, uploaded, message_part):
        self.assertEqual(uploaded.status_code, 200, uploaded.content)  # the backup itself worked
        self.assertEqual(uploaded.data["upload_status"], "completed")
        self.assertEqual(FileVersion.objects.get(pk=version_id).upload_status, "completed")
        copy = ProtectedCopy.objects.get(file_version_id=version_id)
        self.assertEqual(copy.status, ProtectedCopy.Status.FAILED)
        self.assertIn(message_part, copy.error_message)
        self.assertIsNone(copy.retain_until)  # never a date the provider did not confirm
        self.assertEqual(copy.remote_version_id, "")
        warning = self.activity("protected_copy_failed").get()
        self.assertEqual(warning.level, ActivityLog.Level.WARNING)
        self.assertIn(message_part, warning.description)
        self.assertFalse(self.activity("protected_copy_created").exists())
        self.assertEqual(self.recover(version_id), PLAINTEXT)  # and it still recovers

    def test_a_key_that_may_not_set_retention_fails_the_copy_but_not_the_backup(self):
        with mock.patch(UPLOAD_LOCKED, side_effect=ObjectLockPermissionError("no retention rights")):
            version_id, _ct, _key, uploaded = self.backup()
        self.assert_backup_fine_but_copy_failed(version_id, uploaded, "no retention rights")

    def test_a_bucket_that_lost_object_lock_fails_the_copy_and_leaves_nothing_unlocked(self):
        plain_bucket = self.new_bucket()

        def point_the_provider_at_a_bucket_without_object_lock():
            set_credentials(self.locking, self.credentials(plain_bucket))
            self.locking.save()

        version_id, _ct, _key, uploaded = self.backup(
            between=point_the_provider_at_a_bucket_without_object_lock
        )

        self.assert_backup_fine_but_copy_failed(version_id, uploaded, "cannot lock them")
        left = [k for k, _v, _m in self.versions(plain_bucket)]
        self.assertFalse([k for k in left if k.endswith("protected.bin")])  # no unlocked copy

    def test_a_provider_disconnected_after_the_request_fails_the_copy_but_not_the_backup(self):
        version_id, _ct, _key, uploaded = self.backup(
            between=lambda: disconnect_provider(self.locking)
        )

        copy = ProtectedCopy.objects.get()
        self.assertEqual(uploaded.status_code, 200, uploaded.content)  # two other providers remain
        self.assertEqual(copy.status, ProtectedCopy.Status.FAILED)
        self.assertTrue(copy.error_message)
        self.assertEqual(self.activity("protected_copy_failed").count(), 1)

    def test_an_unexpected_error_fails_the_copy_but_never_crashes_the_backup(self):
        with self.assertLogs("backups.manager", level="ERROR"), mock.patch(
            UPLOAD_LOCKED, side_effect=RuntimeError("something odd inside boto")
        ):
            version_id, _ct, _key, uploaded = self.backup()
        self.assert_backup_fine_but_copy_failed(version_id, uploaded, "unexpected error")
        # The internal detail is logged for the developer, not shown to the user.
        self.assertNotIn("boto", ProtectedCopy.objects.get().error_message)

    def test_a_very_long_provider_message_is_cut_short(self):
        with mock.patch(UPLOAD_LOCKED, side_effect=ProviderUnavailableError("x" * 5000)):
            self.backup()
        self.assertLessEqual(len(ProtectedCopy.objects.get().error_message), 500)
        self.assertLessEqual(len(self.activity("protected_copy_failed").get().description), 600)

    def test_if_the_ordinary_backup_fails_the_copy_is_marked_failed_not_left_pending(self):
        for provider in self.locals:
            disconnect_provider(provider)  # only the lock provider remains: too few to back up

        version_id, _ct, _key, uploaded = self.backup()

        self.assertEqual(uploaded.status_code, 503)
        self.assertEqual(FileVersion.objects.get(pk=version_id).upload_status, "failed")
        copy = ProtectedCopy.objects.get()
        self.assertEqual(copy.status, ProtectedCopy.Status.FAILED)
        self.assertIn("did not complete", copy.error_message)
        self.assertEqual(self.stored_versions(), [])  # nothing was uploaded to the lock provider

    # ------------------------------------------------------------ safety

    def test_a_copy_that_is_not_pending_is_never_made_again(self):
        version_id, *_ = self.backup()
        version = FileVersion.objects.get(pk=version_id)
        with mock.patch(UPLOAD_LOCKED) as upload:
            store_protected_copy(version, b"another ciphertext")
        upload.assert_not_called()
        self.assertEqual(len(self.stored_versions()), 2)  # one piece + one protected copy, as before

    def test_a_version_without_a_request_is_left_alone_by_the_copy_step(self):
        version_id, *_ = self.backup(protect=False)
        with mock.patch(UPLOAD_LOCKED) as upload:
            store_protected_copy(FileVersion.objects.get(pk=version_id), b"data")
        upload.assert_not_called()
