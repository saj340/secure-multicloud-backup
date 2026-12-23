"""
Tests for recovering a file from its protected copy (Task 60, Stage 2, step 2.3): an explicit
choice of source, read straight from the Object Lock provider by version id, released only if
it matches the whole-file hash, and independent of every other provider. Through the real API,
against moto, no cloud account.
"""

from pathlib import Path
from unittest import mock

from django.urls import reverse

from accounts.models import User
from monitoring.models import ActivityLog
from protection.crypto import decrypt_bytes
from providers.adapters.base import ProviderUnavailableError
from providers.adapters.local import LocalFolderAdapter
from providers.adapters.s3 import S3Adapter
from providers.manager import disconnect_provider

from .models import ProtectedCopy, RecoveryOperation
from .test_protected_store import PLAINTEXT, ProtectedCopyBase

DOWNLOAD_VERSION = "providers.adapters.s3.S3Adapter.download_version"


class ProtectedRecoveryTests(ProtectedCopyBase):
    def start(self, version_id, **extra):
        return self.client.post(
            reverse("backups:recovery-list"), {"version_id": version_id, **extra}, format="json"
        )

    def fetch(self, operation_id):
        data = self.client.get(reverse("backups:recovery-ciphertext", args=[operation_id]))
        key = self.client.get(reverse("backups:recovery-key", args=[operation_id]))
        return data, key

    def recover_from_copy(self, version_id):
        started = self.start(version_id, source="protected_copy")
        self.assertEqual(started.status_code, 201, started.content)
        data, key = self.fetch(started.data["id"])
        self.assertEqual(data.status_code, 200, data.content)
        return started.data["id"], decrypt_bytes(data.content, key.data["data_key"].encode())

    def protected_backup(self):
        version_id, ciphertext, key, _uploaded = self.backup()
        self.assertEqual(ProtectedCopy.objects.get().status, "protected")
        return version_id, ciphertext, key

    # ----------------------------------------------------- the normal case

    def test_recovering_from_the_copy_returns_the_original_file(self):
        version_id, _ct, _key = self.protected_backup()

        operation_id, plaintext = self.recover_from_copy(version_id)

        self.assertEqual(plaintext, PLAINTEXT)
        operation = RecoveryOperation.objects.get(pk=operation_id)
        self.assertEqual(operation.source, "protected_copy")
        self.assertEqual(operation.status, "in_progress")

    def test_the_recovery_can_be_completed_and_is_listed_with_its_source(self):
        version_id, _ct, _key = self.protected_backup()
        operation_id, _plain = self.recover_from_copy(version_id)

        done = self.client.post(reverse("backups:recovery-complete", args=[operation_id]))
        self.assertEqual(done.data["status"], "completed")
        history = self.client.get(reverse("backups:recovery-list")).data
        self.assertEqual([(h["id"], h["source"]) for h in history], [(operation_id, "protected_copy")])

    def test_a_successful_recovery_records_when_the_copy_was_last_verified(self):
        version_id, _ct, _key = self.protected_backup()
        ProtectedCopy.objects.update(verified_at=None)
        self.recover_from_copy(version_id)
        self.assertIsNotNone(ProtectedCopy.objects.get().verified_at)

    # ------------------------------------------ the reason it exists

    def test_it_works_when_every_distributed_piece_is_gone(self):
        version_id, _ct, _key = self.protected_backup()
        for provider_folder in Path(self._tmp.name).iterdir():
            for piece in provider_folder.rglob("*.bin"):
                piece.unlink()
        for key, _version, _marker in self.stored_versions():
            if "part" in key:
                self.admin.delete_object(Bucket=self.bucket, Key=key)

        ordinary = self.start(version_id)
        gone = self.client.get(reverse("backups:recovery-ciphertext", args=[ordinary.data["id"]]))
        self.assertEqual(gone.status_code, 502)  # the ordinary route really is broken now

        _id, plaintext = self.recover_from_copy(version_id)
        self.assertEqual(plaintext, PLAINTEXT)

    def test_it_works_when_the_other_providers_are_disconnected(self):
        version_id, _ct, _key = self.protected_backup()
        for provider in self.locals:
            disconnect_provider(provider)
        self.assertEqual(self.recover_from_copy(version_id)[1], PLAINTEXT)

    def test_it_does_not_touch_the_other_providers_at_all(self):
        version_id, _ct, _key = self.protected_backup()
        with mock.patch.object(
            LocalFolderAdapter, "download", side_effect=AssertionError("must not be used")
        ):
            self.assertEqual(self.recover_from_copy(version_id)[1], PLAINTEXT)

    def test_it_survives_the_file_being_deleted_by_name(self):
        # An ordinary delete in a versioned bucket only hides the file behind a delete marker.
        # The locked version is still there, and recovery reads it by version id.
        version_id, _ct, _key = self.protected_backup()
        copy = ProtectedCopy.objects.get()
        self.admin.delete_object(Bucket=self.bucket, Key=copy.remote_path)
        self.assertFalse(
            S3Adapter(self.bucket, "test", "test", endpoint_url=self.endpoint).exists(
                copy.remote_path
            )
        )

        self.assertEqual(self.recover_from_copy(version_id)[1], PLAINTEXT)

    def test_it_reads_the_confirmed_version_even_if_a_newer_object_took_the_name(self):
        version_id, ciphertext, _key = self.protected_backup()
        copy = ProtectedCopy.objects.get()
        # Someone writes different bytes at the same name: a newer version, not the locked one.
        self.admin.put_object(Bucket=self.bucket, Key=copy.remote_path, Body=b"not the backup")

        self.assertEqual(self.recover_from_copy(version_id)[1], PLAINTEXT)

    # ------------------------------------------------ it must not lie

    def test_a_copy_that_fails_its_hash_check_is_never_released(self):
        version_id, ciphertext, _key = self.protected_backup()
        tampered = bytearray(ciphertext)
        tampered[10] ^= 0x01

        started = self.start(version_id, source="protected_copy")
        with mock.patch(DOWNLOAD_VERSION, return_value=bytes(tampered)):
            data, _key_response = self.fetch(started.data["id"])

        self.assertEqual(data.status_code, 502)
        self.assertIn("does not match", data.data["detail"])
        self.assertNotIn(bytes(tampered)[:20], data.content)
        operation = RecoveryOperation.objects.get(pk=started.data["id"])
        self.assertEqual(operation.status, "failed")
        warning = ActivityLog.objects.get(action="protected_copy_corrupted")
        self.assertEqual(warning.level, ActivityLog.Level.WARNING)
        self.assertEqual(warning.metadata["provider_ids"], [self.locking.id])

    def test_a_failed_copy_recovery_does_not_quietly_fall_back_to_the_other_route(self):
        # The user chose the protected copy; if it fails they are told, and the ordinary
        # route (which would have worked here) is left for them to choose themselves.
        version_id, _ct, _key = self.protected_backup()
        started = self.start(version_id, source="protected_copy")
        with mock.patch(DOWNLOAD_VERSION, side_effect=ProviderUnavailableError("provider is down")):
            data, _key_response = self.fetch(started.data["id"])

        self.assertEqual(data.status_code, 502)
        self.assertIn("provider is down", data.data["detail"])
        self.assertIn("locking", data.data["detail"])
        self.assertEqual(RecoveryOperation.objects.get().status, "failed")

    def test_a_copy_that_no_longer_exists_at_the_provider_is_reported_clearly(self):
        version_id, _ct, _key = self.protected_backup()
        copy = ProtectedCopy.objects.get()
        self.admin.delete_object(
            Bucket=self.bucket,
            Key=copy.remote_path,
            VersionId=copy.remote_version_id,
            BypassGovernanceRetention=True,
        )

        started = self.start(version_id, source="protected_copy")
        data, _key_response = self.fetch(started.data["id"])

        self.assertEqual(data.status_code, 502)
        self.assertIn("Could not read the protected copy", data.data["detail"])

    def test_the_key_is_not_released_for_a_failed_copy_recovery(self):
        version_id, _ct, _key = self.protected_backup()
        started = self.start(version_id, source="protected_copy")
        with mock.patch(DOWNLOAD_VERSION, side_effect=ProviderUnavailableError("down")):
            self.fetch(started.data["id"])

        key = self.client.get(reverse("backups:recovery-key", args=[started.data["id"]]))
        self.assertEqual(key.status_code, 409)

    # ----------------------------------------- when there is nothing to use

    def assert_refused(self, version_id, **extra):
        response = self.start(version_id, source="protected_copy", **extra)
        self.assertEqual(response.status_code, 409, response.content)
        self.assertIn("no confirmed protected copy", response.data["detail"])
        self.assertFalse(RecoveryOperation.objects.exists())

    def test_a_version_that_never_asked_for_a_copy_is_refused(self):
        version_id, *_ = self.backup(protect=False)
        self.assert_refused(version_id)

    def test_a_failed_or_pending_copy_is_refused(self):
        version_id, *_ = self.protected_backup()
        for status in ("failed", "pending"):
            with self.subTest(status=status):
                ProtectedCopy.objects.update(status=status)
                self.assert_refused(version_id)

    def test_a_protected_copy_without_a_recorded_version_id_is_not_trusted(self):
        version_id, *_ = self.protected_backup()
        ProtectedCopy.objects.update(remote_version_id="")
        started = self.start(version_id, source="protected_copy")
        data, _key_response = self.fetch(started.data["id"])
        self.assertEqual(data.status_code, 502)
        self.assertIn("no confirmed protected copy", data.data["detail"])  # refused, not tried

    def test_a_copy_that_stops_being_confirmed_after_the_recovery_started_is_not_used(self):
        # The state can change between starting and fetching; the check is made again.
        version_id, *_ = self.protected_backup()
        started = self.start(version_id, source="protected_copy")
        ProtectedCopy.objects.update(status="failed")

        with mock.patch(DOWNLOAD_VERSION, side_effect=AssertionError("must not be read")):
            data, _key_response = self.fetch(started.data["id"])

        self.assertEqual(data.status_code, 502)
        self.assertIn("no confirmed protected copy", data.data["detail"])
        self.assertEqual(RecoveryOperation.objects.get().status, "failed")

    # -------------------------------------------------- the choice itself

    def test_the_ordinary_route_is_still_the_default(self):
        version_id, *_ = self.protected_backup()
        started = self.start(version_id)
        self.assertEqual(started.status_code, 201)
        self.assertEqual(started.data["source"], "distributed")
        with mock.patch(DOWNLOAD_VERSION, side_effect=AssertionError("must not be used")):
            data, key = self.fetch(started.data["id"])
        self.assertEqual(decrypt_bytes(data.content, key.data["data_key"].encode()), PLAINTEXT)

    def test_an_unknown_source_is_a_validation_error(self):
        version_id, *_ = self.protected_backup()
        response = self.start(version_id, source="the-cloud")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(RecoveryOperation.objects.exists())

    def test_someone_elses_version_is_a_404_whichever_source_is_asked_for(self):
        version_id, *_ = self.protected_backup()
        stranger = User.objects.create_user(email="other@example.com", password="irrelevant-pass-1")
        self.client.force_authenticate(stranger)
        response = self.start(version_id, source="protected_copy")
        self.assertEqual(response.status_code, 404)
        self.assertFalse(RecoveryOperation.objects.exists())
