"""
Tests for the locked-copy option in the client (Task 60, Stage 2, step 2.4): the New Backup
page, the backup service, the restore service and the formatting helpers. A real server and a
real Object Lock bucket (moto) stand behind the real page, so a ticked checkbox is followed all
the way to a locked object.
"""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from datetime import datetime, timedelta
from unittest import mock

from django.test import SimpleTestCase, override_settings

from backups.models import ProtectedCopy
from providers.adapters.base import ObjectLockPermissionError
from providers.test_object_lock import LockBuckets
from providers.test_s3 import MotoServerMixin

from . import backup_service
from .api_client import ApiError
from .formatting import describe_protected_copy, format_date
from .test_gui import GuiTestCase, wait_until
from .windows.new_backup_page import NewBackupPage
from .windows.progress_panel import OK_STYLE, WARN_STYLE

UPLOAD_LOCKED = "providers.adapters.s3.S3Adapter.upload_locked"


@override_settings(ALLOW_PRIVATE_S3_ENDPOINTS=True)
class ProtectedBackupTestCase(LockBuckets, MotoServerMixin, GuiTestCase):
    def setUp(self):
        super().setUp()
        self.docs = self.tmp / "docs"
        self.docs.mkdir()
        (self.docs / "a.txt").write_text("alpha " * 200)
        for name in ("disk1", "disk2"):
            self.connect_via_api(name)
        self.lock_bucket = self.new_lock_bucket()
        self.locking = self.connect_s3("locking", self.lock_bucket)
        self.plain = self.connect_s3("plain", self.new_bucket())

    def connect_s3(self, name, bucket):
        return self.api.connect_provider("s3_compatible", name, self.credentials(bucket))

    def protection(self, days=2):
        return {"provider_id": self.locking["id"], "retention_days": days, "acknowledged": True}


class ApiAndServiceTests(ProtectedBackupTestCase):
    def test_the_client_can_ask_a_provider_whether_it_supports_object_lock(self):
        self.assertTrue(self.api.provider_supports_object_lock(self.locking["id"]))
        self.assertFalse(self.api.provider_supports_object_lock(self.plain["id"]))

    def test_a_backup_with_protection_reports_the_confirmed_copy_per_file(self):
        result = backup_service.run_backup(
            self.api, "docs", [str(self.docs)], protection=self.protection(3)
        )

        self.assertEqual(result.status, "completed")
        (path, copy), = result.protected.items()
        self.assertTrue(path.endswith("a.txt"))
        self.assertEqual(copy["status"], "protected")
        self.assertEqual(copy["retention_days"], 3)
        self.assertEqual(copy["provider_name"], "locking")

    def test_a_backup_without_protection_has_no_copies_and_asks_for_none(self):
        result = backup_service.run_backup(self.api, "docs", [str(self.docs)])
        self.assertEqual(result.protected, {})
        self.assertFalse(ProtectedCopy.objects.exists())

    def test_a_rerun_can_also_ask_for_a_locked_copy(self):
        first = backup_service.run_backup(self.api, "docs", [str(self.docs)])
        again = backup_service.rerun_backup(self.api, first.job_id, protection=self.protection())
        self.assertEqual(len(again.protected), 1)

    def test_a_failed_copy_is_reported_while_the_backup_itself_succeeds(self):
        with mock.patch(UPLOAD_LOCKED, side_effect=ObjectLockPermissionError("no retention rights")):
            result = backup_service.run_backup(
                self.api, "docs", [str(self.docs)], protection=self.protection()
            )
        self.assertEqual(result.status, "completed")
        (_path, copy), = result.protected.items()
        self.assertEqual(copy["status"], "failed")
        self.assertIn("no retention rights", copy["error_message"])

    def test_a_refused_request_is_a_failed_file_not_a_crash(self):
        bad = {**self.protection(), "provider_id": self.plain["id"]}  # no Object Lock there
        result = backup_service.run_backup(self.api, "docs", [str(self.docs)], protection=bad)
        self.assertEqual(result.status, "failed")
        (reason,) = result.failed.values()
        self.assertIn("Object Lock", reason)

    def test_restoring_from_the_protected_copy_writes_the_original_file(self):
        result = backup_service.run_backup(
            self.api, "docs", [str(self.docs)], protection=self.protection()
        )
        version_id = self.api.get_job(result.job_id)["files"][0]["versions"][0]["id"]
        target = self.tmp / "restored.txt"

        backup_service.restore_version(
            self.api, version_id, target, source="protected_copy"
        )

        self.assertEqual(target.read_text(), "alpha " * 200)
        self.assertEqual(self.api.list_recoveries()[0]["source"], "protected_copy")

    def test_restoring_from_a_copy_that_does_not_exist_is_refused_clearly(self):
        result = backup_service.run_backup(self.api, "docs", [str(self.docs)])
        version_id = self.api.get_job(result.job_id)["files"][0]["versions"][0]["id"]
        target = self.tmp / "restored.txt"

        with self.assertRaises(ApiError) as caught:
            backup_service.restore_version(self.api, version_id, target, source="protected_copy")

        self.assertIn("no confirmed protected copy", str(caught.exception))
        self.assertFalse(target.exists())


class NewBackupPageProtectionTests(ProtectedBackupTestCase):
    def setUp(self):
        super().setUp()
        self.page = NewBackupPage(self.api)
        self.addCleanup(self.page.deleteLater)
        self.page._readiness_known = False
        self.page.refresh()
        self.assertTrue(wait_until(lambda: self.page._readiness_known))
        self.page.add_paths([str(self.docs)])

    def open_option(self):
        self.page.protect_checkbox.setChecked(True)
        self.assertTrue(wait_until(lambda: self.page._lock_loaded))

    def finish(self):
        self.assertTrue(wait_until(lambda: not self.page._busy))

    # ------------------------------------------------------------ the option

    def test_the_option_is_off_and_hidden_by_default_and_changes_nothing(self):
        self.assertFalse(self.page.protect_checkbox.isChecked())
        self.assertTrue(self.page.protect_box.isHidden())
        self.assertIsNone(self.page.protection())
        self.assertTrue(self.page.start_button.isEnabled())

    def test_ticking_it_shows_the_explanation_including_the_trade_off(self):
        self.open_option()
        self.assertFalse(self.page.protect_box.isHidden())
        text = " ".join(label.text() for label in self.page.protect_box.findChildren(type(self.page.release_label)))
        self.assertIn("one complete, encrypted copy", text)
        self.assertIn("holds a whole", text)  # the honest trade-off, not just the benefit

    def test_only_providers_that_really_support_object_lock_are_offered(self):
        self.open_option()
        offered = [
            (self.page.protect_provider.itemText(i), self.page.protect_provider.itemData(i))
            for i in range(self.page.protect_provider.count())
        ]
        self.assertEqual(offered, [("locking", self.locking["id"])])  # not the plain bucket, not the disks

    def test_a_provider_that_cannot_be_asked_is_left_out_not_fatal(self):
        real = self.api.provider_supports_object_lock

        def flaky(provider_id):
            if provider_id == self.locking["id"]:
                raise ApiError("timed out", 500)
            return real(provider_id)

        with mock.patch.object(self.api, "provider_supports_object_lock", side_effect=flaky):
            self.open_option()

        self.assertEqual(self.page.protect_provider.count(), 0)
        self.assertIn("None of your connected providers", self.page.protect_status.text())

    def test_disconnected_providers_are_not_even_asked(self):
        spare = self.connect_s3("spare", self.new_lock_bucket())
        self.api.disconnect_provider(spare["id"])
        asked = []
        real = self.api.provider_supports_object_lock

        def record(provider_id):
            asked.append(provider_id)
            return real(provider_id)

        with mock.patch.object(self.api, "provider_supports_object_lock", side_effect=record):
            self.open_option()

        self.assertNotIn(spare["id"], asked)
        self.assertIn(self.locking["id"], asked)

    def test_the_request_does_not_claim_a_confirmation_the_user_has_not_given(self):
        self.open_option()
        self.assertFalse(self.page.ack_checkbox.isChecked())
        self.assertIs(self.page.protection()["acknowledged"], False)

    def test_with_no_capable_provider_it_says_so_and_backing_up_without_a_copy_still_works(self):
        with mock.patch.object(self.api, "provider_supports_object_lock", return_value=False):
            self.open_option()

        self.assertIn("None of your connected providers", self.page.protect_status.text())
        self.assertFalse(self.page.start_button.isEnabled())  # a locked copy was asked for

        self.page.protect_checkbox.setChecked(False)
        self.assertTrue(self.page.start_button.isEnabled())
        self.assertIsNone(self.page.protection())

    # ---------------------------------------------------------- the required choice

    def test_it_cannot_start_until_the_user_has_confirmed_they_understand(self):
        self.open_option()
        self.assertFalse(self.page.ack_checkbox.isChecked())
        self.assertFalse(self.page.start_button.isEnabled())

        self.page.ack_checkbox.setChecked(True)
        self.assertTrue(self.page.start_button.isEnabled())

        self.page.ack_checkbox.setChecked(False)
        self.assertFalse(self.page.start_button.isEnabled())

    def test_starting_by_other_means_without_the_confirmation_is_refused_with_a_message(self):
        self.open_option()
        with mock.patch.object(backup_service, "run_backup") as run:
            self.page.start_backup()
        run.assert_not_called()
        self.assertIn("confirm you understand", self.page.panel.result_label.text())

    def test_the_exact_release_date_is_shown_and_follows_the_number_of_days(self):
        self.open_option()
        for days in (1, 30, 3000):
            self.page.protect_days.setValue(days)
            expected = (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%d")
            self.assertIn(expected, self.page.release_label.text())

    def test_the_retention_is_limited_to_one_to_3000_days(self):
        self.assertEqual((self.page.protect_days.minimum(), self.page.protect_days.maximum()), (1, 3000))
        self.page.protect_days.setValue(99999)
        self.assertEqual(self.page.protect_days.value(), 3000)

    def test_the_request_carries_the_chosen_provider_days_and_acknowledgement(self):
        self.open_option()
        self.page.protect_days.setValue(45)
        self.page.ack_checkbox.setChecked(True)
        self.assertEqual(
            self.page.protection(),
            {"provider_id": self.locking["id"], "retention_days": 45, "acknowledged": True},
        )

    # ------------------------------------------------------------ doing it

    def test_a_locked_backup_runs_end_to_end_and_the_message_names_provider_and_date(self):
        self.open_option()
        self.page.protect_days.setValue(2)
        self.page.ack_checkbox.setChecked(True)

        self.page.start_backup()
        self.finish()

        copy = ProtectedCopy.objects.get()
        self.assertEqual(copy.status, "protected")
        head = self.admin.head_object(
            Bucket=self.lock_bucket, Key=copy.remote_path, VersionId=copy.remote_version_id
        )
        self.assertEqual(head["ObjectLockMode"], "GOVERNANCE")  # locked at the provider itself
        message = self.page.panel.result_label.text()
        self.assertIn("locked copy at locking", message)
        self.assertIn(format_date(copy.retain_until.isoformat()), message)
        self.assertEqual(self.page.paths(), [])  # cleared, as after any successful backup

    def test_the_confirmation_is_cleared_after_each_backup(self):
        self.open_option()
        self.page.ack_checkbox.setChecked(True)
        self.page.start_backup()
        self.finish()

        self.assertFalse(self.page.ack_checkbox.isChecked())
        self.page.add_paths([str(self.docs)])
        self.assertFalse(self.page.start_button.isEnabled())  # needs a fresh confirmation

    def test_a_copy_that_could_not_be_made_is_a_visible_warning_not_a_silent_gap(self):
        self.open_option()
        self.page.ack_checkbox.setChecked(True)

        with mock.patch(UPLOAD_LOCKED, side_effect=ObjectLockPermissionError("no retention rights")):
            self.page.start_backup()
            self.finish()

        message = self.page.panel.result_label.text()
        self.assertIn("Backup completed", message)
        self.assertIn("could NOT be given a locked copy", message)
        self.assertIn("no locked copy of it", message)
        self.assertFalse(self.page.panel.failures_box.isHidden())
        self.assertIn("no retention rights", self.page.panel.failures_box.toPlainText())
        self.assertEqual(ProtectedCopy.objects.get().status, "failed")
        # Amber like any warning, never the green of a clean success.
        self.assertEqual(self.page.panel.result_label.styleSheet(), WARN_STYLE)

    def test_a_clean_locked_backup_is_shown_in_the_success_colour(self):
        self.open_option()
        self.page.ack_checkbox.setChecked(True)
        self.page.start_backup()
        self.finish()
        self.assertEqual(self.page.panel.result_label.styleSheet(), OK_STYLE)
        self.assertTrue(self.page.panel.failures_box.isHidden())

    def test_without_the_option_a_backup_is_exactly_as_before(self):
        self.page.start_backup()
        self.finish()
        self.assertIn("Backup completed", self.page.panel.result_label.text())
        self.assertNotIn("locked copy", self.page.panel.result_label.text())
        self.assertFalse(ProtectedCopy.objects.exists())

    def test_the_option_cannot_be_changed_while_a_backup_is_running(self):
        self.open_option()
        self.page.ack_checkbox.setChecked(True)
        self.page._busy = True
        self.page._update_controls()
        for widget in (
            self.page.protect_checkbox,
            self.page.protect_provider,
            self.page.protect_days,
            self.page.ack_checkbox,
        ):
            self.assertFalse(widget.isEnabled())
        self.page._busy = False
        self.page._update_controls()
        self.assertTrue(self.page.protect_days.isEnabled())


class FormattingTests(SimpleTestCase):
    def test_a_confirmed_copy_shows_its_release_date_in_green(self):
        text, color = describe_protected_copy(
            {"status": "protected", "retain_until": "2027-03-05T12:00:00Z"}
        )
        self.assertEqual(text, f"Protected until {format_date('2027-03-05T12:00:00Z')}")
        self.assertEqual(color, "#1b7f3b")

    def test_a_failed_copy_is_amber_and_a_pending_one_grey(self):
        self.assertEqual(
            describe_protected_copy({"status": "failed", "retain_until": None}),
            ("Protected copy failed", "#b26a00"),
        )
        self.assertEqual(
            describe_protected_copy({"status": "pending", "retain_until": None}),
            ("Protected copy pending", "#6b6b6b"),
        )

    def test_no_copy_shows_nothing(self):
        self.assertIsNone(describe_protected_copy(None))

    def test_a_missing_date_is_a_dash_not_a_crash(self):
        self.assertEqual(format_date(None), "—")
