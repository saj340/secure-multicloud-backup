"""
Tests for the locked-copy parts of the history, recover and activity screens (Task 60, Stage 2,
step 2.4): the "Locked copy" column, restoring from the locked copy, and the hint offered when
an ordinary restore fails. Real pages, a real server and a real Object Lock bucket (moto).
"""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from unittest import mock

from django.test import SimpleTestCase

from providers.adapters.base import ObjectLockPermissionError

from . import backup_service
from .formatting import format_date
from .test_gui import wait_until
from .test_protected_backup import UPLOAD_LOCKED, ProtectedBackupTestCase
from .windows.activity_page import describe_event
from .windows.backup_tree import BackupTree
from .windows.history_page import HistoryPage
from .windows.recover_page import RecoverPage

SAVE_DIALOG = "client.windows.recover_page.QFileDialog.getSaveFileName"
LOCKED_COLUMN = 4


class ScreenTestCase(ProtectedBackupTestCase):
    def setUp(self):
        super().setUp()
        (self.docs / "plain.txt").write_text("no locked copy of this one")
        self.protected = backup_service.run_backup(
            self.api, "locked", [str(self.docs / "a.txt")], protection=self.protection(5)
        )
        self.ordinary = backup_service.run_backup(self.api, "ordinary", [str(self.docs / "plain.txt")])

    def load(self, page):
        page.refresh()
        self.assertTrue(wait_until(lambda: not page._busy))

    def version_ids(self):
        jobs = {j["name"]: self.api.get_job(j["id"]) for j in self.api.list_jobs()}
        return (
            jobs["locked"]["files"][0]["versions"][0]["id"],
            jobs["ordinary"]["files"][0]["versions"][0]["id"],
        )

    def select_version(self, tree, name, version_number=1):
        """Select the 'Version N' row under the backup called name."""
        for i in range(tree.topLevelItemCount()):
            job = tree.topLevelItem(i)
            if job.text(0) != name:
                continue
            file_item = job.child(0)
            for j in range(file_item.childCount()):
                if file_item.child(j).text(0) == f"Version {version_number}":
                    tree.setCurrentItem(file_item.child(j))
                    return file_item.child(j)
        self.fail(f"no such version under {name}")

    def destroy_ordinary_pieces(self):
        for folder in ("disk1", "disk2"):
            for piece in (self.tmp / folder).rglob("*.bin"):
                piece.unlink()
        for key, _version, _marker in self.versions(self.lock_bucket):
            if "part" in key:
                self.admin.delete_object(Bucket=self.lock_bucket, Key=key)


class BackupTreeTests(ScreenTestCase):
    def setUp(self):
        super().setUp()
        self.tree = BackupTree()
        self.addCleanup(self.tree.deleteLater)
        self.tree.load(backup_service.load_backups(self.api))

    def test_a_confirmed_copy_shows_its_release_date_next_to_the_version(self):
        item = self.select_version(self.tree, "locked")
        copy = self.api.get_job(self.protected.job_id)["files"][0]["versions"][0]["protected_copy"]
        self.assertEqual(self.tree.headerItem().text(LOCKED_COLUMN), "Locked copy")
        self.assertEqual(item.text(LOCKED_COLUMN), f"Protected until {format_date(copy['retain_until'])}")
        self.assertIn("locking", item.toolTip(LOCKED_COLUMN))

    def test_a_version_without_a_copy_shows_nothing_in_that_column(self):
        self.assertEqual(self.select_version(self.tree, "ordinary").text(LOCKED_COLUMN), "")

    def test_a_failed_copy_says_so_and_gives_the_reason_on_hover(self):
        with mock.patch(UPLOAD_LOCKED, side_effect=ObjectLockPermissionError("no retention rights")):
            backup_service.run_backup(
                self.api, "broken", [str(self.docs / "a.txt")], protection=self.protection()
            )
        self.tree.load(backup_service.load_backups(self.api))

        item = self.select_version(self.tree, "broken")

        self.assertEqual(item.text(LOCKED_COLUMN), "Protected copy failed")
        self.assertIn("no retention rights", item.toolTip(LOCKED_COLUMN))

    def test_only_a_version_with_a_confirmed_copy_can_be_restored_from_one(self):
        self.select_version(self.tree, "locked")
        self.assertIsNotNone(self.tree.selected_protected_version())
        self.select_version(self.tree, "ordinary")
        self.assertIsNone(self.tree.selected_protected_version())

    def test_a_failed_copy_does_not_count_as_one_to_restore_from(self):
        with mock.patch(UPLOAD_LOCKED, side_effect=ObjectLockPermissionError("nope")):
            backup_service.run_backup(
                self.api, "broken", [str(self.docs / "a.txt")], protection=self.protection()
            )
        self.tree.load(backup_service.load_backups(self.api))
        self.select_version(self.tree, "broken")
        self.assertIsNone(self.tree.selected_protected_version())
        self.assertIsNotNone(self.tree.selected_recoverable_version())  # the ordinary backup is fine

    def test_selecting_the_file_picks_its_newest_version_for_the_locked_copy_too(self):
        for i in range(self.tree.topLevelItemCount()):
            if self.tree.topLevelItem(i).text(0) == "locked":
                self.tree.setCurrentItem(self.tree.topLevelItem(i).child(0))
        self.assertEqual(self.tree.selected_protected_version()["version_number"], 1)

    def test_nothing_selected_means_no_locked_restore(self):
        self.tree.clearSelection()
        self.assertIsNone(self.tree.selected_protected_version())


class HistoryPageTests(ScreenTestCase):
    def test_the_history_page_shows_the_locked_copy_column(self):
        page = HistoryPage(self.api)
        self.addCleanup(page.deleteLater)
        self.load(page)
        item = self.select_version(page.tree, "locked")
        self.assertTrue(item.text(LOCKED_COLUMN).startswith("Protected until"))


class RecoverPageTests(ScreenTestCase):
    def setUp(self):
        super().setUp()
        self.page = RecoverPage(self.api)
        self.addCleanup(self.page.deleteLater)
        self.load(self.page)

    def finish(self):
        self.assertTrue(wait_until(lambda: not self.page._busy))

    def restore_via_dialog(self, button, destination):
        with mock.patch(SAVE_DIALOG, return_value=(str(destination), "")) as dialog:
            button.click()
        self.finish()
        return dialog

    # ---------------------------------------------------------------- button

    def test_the_locked_copy_button_follows_the_selection(self):
        self.assertFalse(self.page.restore_copy_button.isEnabled())  # nothing selected

        self.select_version(self.page.tree, "locked")
        self.assertTrue(self.page.restore_copy_button.isEnabled())
        self.assertTrue(self.page.restore_button.isEnabled())

        self.select_version(self.page.tree, "ordinary")
        self.assertFalse(self.page.restore_copy_button.isEnabled())
        self.assertTrue(self.page.restore_button.isEnabled())

    def test_the_locked_copy_button_is_off_while_something_is_running(self):
        self.select_version(self.page.tree, "locked")
        self.page._busy = True
        self.page._update_buttons()
        self.assertFalse(self.page.restore_copy_button.isEnabled())

    # -------------------------------------------------------------- restoring

    def test_restoring_from_the_locked_copy_writes_the_file_and_the_history_says_so(self):
        self.select_version(self.page.tree, "locked")
        target = self.tmp / "from_copy.txt"

        self.restore_via_dialog(self.page.restore_copy_button, target)

        self.assertEqual(target.read_text(), "alpha " * 200)
        self.assertIn("Restored to", self.page.panel.result_label.text())
        self.assertTrue(wait_until(lambda: self.page.history_table.rowCount() == 1))
        self.assertEqual(self.page.history_table.item(0, 5).text(), "Locked copy")

    def test_an_ordinary_restore_is_listed_as_coming_from_your_providers(self):
        self.select_version(self.page.tree, "ordinary")
        self.restore_via_dialog(self.page.restore_button, self.tmp / "ordinary.txt")
        self.assertTrue(wait_until(lambda: self.page.history_table.rowCount() == 1))
        self.assertEqual(self.page.history_table.item(0, 5).text(), "Your providers")

    def test_the_headline_case_every_ordinary_piece_gone_the_locked_copy_still_restores(self):
        self.destroy_ordinary_pieces()
        self.select_version(self.page.tree, "locked")

        # The ordinary restore fails, and tells the user what to do about it.
        broken = self.tmp / "broken.txt"
        self.restore_via_dialog(self.page.restore_button, broken)
        message = self.page.panel.result_label.text()
        self.assertFalse(broken.exists())
        self.assertIn("Restore from locked copy", message)

        # Then the locked copy brings the file back, byte for byte.
        self.select_version(self.page.tree, "locked")
        good = self.tmp / "recovered.txt"
        self.restore_via_dialog(self.page.restore_copy_button, good)
        self.assertEqual(good.read_text(), "alpha " * 200)

    def test_a_failed_ordinary_restore_of_a_version_without_a_copy_gets_no_such_hint(self):
        self.destroy_ordinary_pieces()
        self.select_version(self.page.tree, "ordinary")

        self.restore_via_dialog(self.page.restore_button, self.tmp / "gone.txt")

        self.assertNotIn("locked copy", self.page.panel.result_label.text().lower())

    def test_the_hint_does_not_stick_to_a_later_restore(self):
        self.destroy_ordinary_pieces()
        self.select_version(self.page.tree, "locked")
        self.restore_via_dialog(self.page.restore_button, self.tmp / "x.txt")  # fails, with the hint
        self.select_version(self.page.tree, "ordinary")
        self.restore_via_dialog(self.page.restore_button, self.tmp / "y.txt")  # also fails
        self.assertNotIn("Restore from locked copy", self.page.panel.result_label.text())

    def test_cancelling_the_save_dialog_does_nothing(self):
        self.select_version(self.page.tree, "locked")
        with mock.patch(SAVE_DIALOG, return_value=("", "")), mock.patch.object(
            backup_service, "restore_version"
        ) as restore:
            self.page.restore_copy_button.click()
        restore.assert_not_called()
        self.assertFalse(self.page._busy)

    def test_a_copy_that_cannot_be_read_is_reported_with_a_clear_message(self):
        self.select_version(self.page.tree, "locked")
        with mock.patch(
            "providers.adapters.s3.S3Adapter.download_version",
            side_effect=ObjectLockPermissionError("provider says no"),
        ):
            self.restore_via_dialog(self.page.restore_copy_button, self.tmp / "z.txt")
        self.assertIn("Could not read the protected copy", self.page.panel.result_label.text())
        self.assertFalse((self.tmp / "z.txt").exists())


class ActivityLabelTests(SimpleTestCase):
    def test_the_new_events_read_clearly(self):
        self.assertEqual(describe_event("protected_copy_created"), "Locked copy created")
        self.assertEqual(describe_event("protected_copy_failed"), "Locked copy not made")
        self.assertEqual(describe_event("protected_copy_corrupted"), "Locked copy failed its check")
