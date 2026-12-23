from pathlib import Path

from PySide6.QtGui import QFont

from client.formatting import format_date
from PySide6.QtWidgets import QLabel, QPlainTextEdit, QProgressBar, QVBoxLayout, QWidget

OK_STYLE = "color: #1b7f3b;"
ERROR_STYLE = "color: #b00020;"
WARN_STYLE = "color: #b26a00;"

STAGE_TEXT = {
    "preparing": "Preparing…",
    "protecting": "Protecting — encrypting on this device",
    "uploading": "Uploading the encrypted data",
    "downloading": "Downloading the encrypted data",
    "decrypting": "Decrypting on this device",
    "completed": "Completed",
}


def files_text(count):
    return f"{count} file" if count == 1 else f"{count} files"


class ProgressPanel(QWidget):
    """What a backup or restore shows while it runs and once it has finished."""

    def __init__(self):
        super().__init__()
        body_font = QFont()
        body_font.setPointSize(11)

        self.stage_label = QLabel("")
        self.stage_label.setFont(body_font)
        self.file_label = QLabel("")
        self.file_label.setFont(body_font)
        self.file_label.setStyleSheet("color: #555555;")
        self.progress_bar = QProgressBar()
        self.progress_bar.setTextVisible(False)

        self.result_label = QLabel("")
        self.result_label.setFont(body_font)
        self.result_label.setWordWrap(True)

        self.failures_box = QPlainTextEdit()
        self.failures_box.setReadOnly(True)
        self.failures_box.setMaximumHeight(120)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        for widget in (
            self.stage_label,
            self.file_label,
            self.progress_bar,
            self.result_label,
            self.failures_box,
        ):
            layout.addWidget(widget)

        self._set_progress_visible(False)
        self.failures_box.hide()

    def start(self):
        self.show_message("", OK_STYLE)
        self.failures_box.hide()
        self.stage_label.setText(STAGE_TEXT["preparing"])
        self.file_label.setText("")
        self.progress_bar.setRange(0, 0)  # busy indicator until a total is known
        self._set_progress_visible(True)

    def progress(self, stage, detail, done=None, total=None):
        if stage in STAGE_TEXT:
            self.stage_label.setText(STAGE_TEXT[stage])
        if total:
            self.progress_bar.setRange(0, total)
            if stage in ("processed", "completed"):
                self.progress_bar.setValue(done)
        # Restoring a whole backup reports "downloading" with a count; restoring one file doesn't.
        if stage in ("protecting", "uploading", "downloading") and total:
            self.file_label.setText(f"{Path(detail).name}  ({done + 1} of {total})")

    def show_restore_summary(self, summary) -> bool:
        """Show how restoring a whole backup ended. Returns True if nothing went wrong."""
        self.file_label.setText("")
        parts = [f"Restored {files_text(len(summary.restored))}"]
        if summary.skipped:
            parts.append(f"{len(summary.skipped)} already there and left alone")
        if summary.failed:
            parts.append(f"{len(summary.failed)} could not be restored")
        message = ", ".join(parts) + "."

        if not summary.failed:
            self.failures_box.hide()
            self.stage_label.setText(STAGE_TEXT["completed"])
            self.progress_bar.setRange(0, 1)
            self.progress_bar.setValue(1)
            self.show_message(message, OK_STYLE)
            return True

        self.failures_box.setPlainText(
            "\n".join(f"{path}\n    {reason}" for path, reason in summary.failed.items())
        )
        self.failures_box.show()
        self.stage_label.setText("Finished with problems")
        # Some files back is a partial success, none is a failure.
        self.show_message(message, WARN_STYLE if summary.restored else ERROR_STYLE)
        return False

    def show_message(self, message, style):
        self.result_label.setStyleSheet(style)
        self.result_label.setText(message)

    def show_backup_result(self, result) -> bool:
        """Show how a backup run ended. Returns True if every file was backed up."""
        self.file_label.setText("")
        total = len(result.succeeded) + len(result.failed)

        if result.status == "completed":
            message = (
                f"Backup completed: {files_text(total)} encrypted and stored across your providers."
            )
            return self._show_completed_with_copies(message, result)

        if result.failed:
            message = (
                f"Backup finished with problems: {len(result.failed)} of {files_text(total)} "
                "could not be backed up."
            )
            self.failures_box.setPlainText(
                "\n".join(f"{path}\n    {reason}" for path, reason in result.failed.items())
            )
            self.failures_box.show()
        else:
            message = "The server reported this backup as failed."
        self.stage_label.setText("Finished with problems")
        self.show_message(message, ERROR_STYLE)
        return False

    def _show_completed_with_copies(self, message, result) -> bool:
        """A completed backup, plus what became of the locked copies if any were asked for."""
        copies = getattr(result, "protected", {}) or {}
        made = [c for c in copies.values() if c["status"] == "protected"]
        missing = {path: c for path, c in copies.items() if c["status"] != "protected"}
        if made:
            until = min(c["retain_until"] for c in made)
            where = ", ".join(sorted({c["provider_name"] for c in made}))
            message += (
                f" {files_text(len(made))} also kept as a locked copy at {where}, "
                f"which cannot be deleted before {format_date(until)}."
            )
        if not missing:
            self.failures_box.hide()
            self.show_message(message, OK_STYLE)
            return True

        # The backup itself worked, so this is a warning, not a failure.
        message += (
            f" {files_text(len(missing))} could NOT be given a locked copy: "
            "the normal backup is safe, but there is no locked copy of it."
        )
        self.failures_box.setPlainText(
            "\n".join(
                f"{path}\n    {copy['error_message'] or 'The locked copy was not made.'}"
                for path, copy in missing.items()
            )
        )
        self.failures_box.show()
        self.show_message(message, WARN_STYLE)
        return True

    def finish_ok(self, message):
        self.stage_label.setText(STAGE_TEXT["completed"])
        self.file_label.setText("")
        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(1)
        self.show_message(message, OK_STYLE)

    def show_failure(self, message):
        self._set_progress_visible(False)
        self.show_message(message, ERROR_STYLE)

    def show_notice(self, message):
        """A neutral message for something that wasn't a failure, such as a cancelled restore."""
        self._set_progress_visible(False)
        self.failures_box.hide()
        self.show_message(message, "color: #555555;")

    def _set_progress_visible(self, visible):
        for widget in (self.stage_label, self.file_label, self.progress_bar):
            widget.setVisible(visible)
