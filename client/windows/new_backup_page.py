from datetime import datetime, timedelta

from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from client.api_client import ApiClient
from client.backup_service import run_backup
from client.workers import run_in_background

from .progress_panel import ERROR_STYLE, WARN_STYLE, ProgressPanel

MIN_PROVIDERS = 2
SPLIT_PROVIDERS = 3  # with fewer than this each provider gets a whole (encrypted) copy
MIN_RETENTION_DAYS = 1
MAX_RETENTION_DAYS = 3000
DEFAULT_RETENTION_DAYS = 1  # short while the feature is being proven; the user picks the real one

PROTECTION_EXPLANATION = (
    "A locked copy is one complete, encrypted copy of each file, kept at a single provider "
    "that supports Object Lock. Until the date below, nobody can delete or change it, not even "
    "you, and not even if your account or this app is compromised. The trade-off: that provider "
    "holds a whole (still encrypted) copy of every file, which a normal backup split over three "
    "or more providers never does."
)


def mirroring_notice(unreachable: int) -> str:
    """Shown when a backup would be mirrored. It informs; it does not block."""
    if unreachable:
        start = (
            f"Only {MIN_PROVIDERS} of your providers are reachable, so this backup will be "
            "mirrored: each of those two will hold a complete encrypted copy of your files. "
            "Fix or reconnect the other one under Cloud Providers to avoid this."
        )
    else:
        start = (
            f"With only {MIN_PROVIDERS} providers this backup will be mirrored: each of them "
            "will hold a complete encrypted copy of your files. Connect a third provider so "
            "that no single one holds all of it."
        )
    return f"{start} You can still start the backup."


def default_backup_name():
    return f"Backup {datetime.now():%Y-%m-%d %H:%M}"


class NewBackupPage(QWidget):
    def __init__(self, api_client: ApiClient):
        super().__init__()
        self.api_client = api_client
        self._busy = False
        self._ready = False
        self._readiness_known = False

        title_font = QFont()
        title_font.setPointSize(16)
        title_font.setBold(True)
        body_font = QFont()
        body_font.setPointSize(11)

        title = QLabel("New Backup")
        title.setFont(title_font)

        self.warning_label = QLabel("")
        self.warning_label.setStyleSheet(WARN_STYLE)
        self.warning_label.setFont(body_font)
        self.warning_label.setWordWrap(True)
        self.warning_label.hide()

        name_label = QLabel("Backup name")
        name_label.setFont(body_font)
        self.name_input = QLineEdit(default_backup_name())
        self.name_input.setFont(body_font)
        self.name_input.setMinimumHeight(34)

        list_label = QLabel("Files and folders to back up")
        list_label.setFont(body_font)
        self.paths_list = QListWidget()
        self.paths_list.setFont(body_font)
        self.paths_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)

        self.add_files_button = QPushButton("Add files…")
        self.add_folder_button = QPushButton("Add folder…")
        self.remove_button = QPushButton("Remove selected")
        self.clear_button = QPushButton("Clear")
        for button in (
            self.add_files_button,
            self.add_folder_button,
            self.remove_button,
            self.clear_button,
        ):
            button.setFont(body_font)
            button.setMinimumHeight(34)
        self.add_files_button.clicked.connect(self.add_files)
        self.add_folder_button.clicked.connect(self.add_folder)
        self.remove_button.clicked.connect(self.remove_selected)
        self.clear_button.clicked.connect(self.clear_selection)
        self.paths_list.itemSelectionChanged.connect(self._update_controls)

        selection_buttons = QHBoxLayout()
        selection_buttons.addWidget(self.add_files_button)
        selection_buttons.addWidget(self.add_folder_button)
        selection_buttons.addStretch()
        selection_buttons.addWidget(self.remove_button)
        selection_buttons.addWidget(self.clear_button)

        self._build_protection_widgets(body_font)

        self.start_button = QPushButton("Start backup")
        self.start_button.setFont(body_font)
        self.start_button.setMinimumHeight(40)
        self.start_button.clicked.connect(self.start_backup)

        self.panel = ProgressPanel()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(10)
        layout.addWidget(title)
        layout.addWidget(self.warning_label)
        layout.addWidget(name_label)
        layout.addWidget(self.name_input)
        layout.addWidget(list_label)
        layout.addWidget(self.paths_list, 1)
        layout.addLayout(selection_buttons)
        layout.addWidget(self.protect_checkbox)
        layout.addWidget(self.protect_box)
        layout.addWidget(self.start_button)
        layout.addWidget(self.panel)

        self._update_controls()

    # ------------------------------------------------------ locked copy

    def _build_protection_widgets(self, body_font):
        self._lock_loaded = False
        self._lock_loading = False

        self.protect_checkbox = QCheckBox("Also keep a locked, protected copy (Object Lock)")
        self.protect_checkbox.setFont(body_font)
        self.protect_checkbox.toggled.connect(self._protection_toggled)

        explanation = QLabel(PROTECTION_EXPLANATION)
        explanation.setFont(body_font)
        explanation.setWordWrap(True)
        explanation.setStyleSheet("color: #555555;")

        self.protect_provider = QComboBox()
        self.protect_provider.setFont(body_font)
        self.protect_provider.currentIndexChanged.connect(self._update_controls)

        self.protect_days = QSpinBox()
        self.protect_days.setFont(body_font)
        self.protect_days.setRange(MIN_RETENTION_DAYS, MAX_RETENTION_DAYS)
        self.protect_days.setValue(DEFAULT_RETENTION_DAYS)
        self.protect_days.setSuffix(" days")
        self.protect_days.valueChanged.connect(self._update_release_label)

        self.release_label = QLabel("")
        self.release_label.setFont(body_font)
        self.release_label.setStyleSheet(WARN_STYLE)

        self.protect_status = QLabel("")
        self.protect_status.setFont(body_font)
        self.protect_status.setWordWrap(True)
        self.protect_status.setStyleSheet(WARN_STYLE)
        self.protect_status.hide()

        self.ack_checkbox = QCheckBox(
            "I understand the locked copy cannot be deleted by anyone until that date, "
            "and that this provider will hold a complete encrypted copy of each file."
        )
        self.ack_checkbox.setFont(body_font)
        self.ack_checkbox.toggled.connect(self._update_controls)

        row = QHBoxLayout()
        row.addWidget(QLabel("Store it at"))
        row.addWidget(self.protect_provider, 1)
        row.addWidget(QLabel("Keep it locked for"))
        row.addWidget(self.protect_days)

        self.protect_box = QWidget()
        box_layout = QVBoxLayout(self.protect_box)
        box_layout.setContentsMargins(24, 0, 0, 0)
        box_layout.setSpacing(6)
        box_layout.addWidget(explanation)
        box_layout.addLayout(row)
        box_layout.addWidget(self.release_label)
        box_layout.addWidget(self.protect_status)
        box_layout.addWidget(self.ack_checkbox)
        self.protect_box.hide()
        self._update_release_label()

    def _update_release_label(self):
        until = datetime.now() + timedelta(days=self.protect_days.value())
        self.release_label.setText(f"It cannot be deleted before {until:%Y-%m-%d}.")

    def _protection_toggled(self, checked):
        self.protect_box.setVisible(checked)
        if checked and not self._lock_loaded and not self._lock_loading:
            self._load_lock_providers()
        self._update_controls()

    def _load_lock_providers(self):
        self._lock_loading = True
        self.protect_status.setText("Checking which of your providers support Object Lock…")
        self.protect_status.show()
        run_in_background(
            self._find_lock_providers, self._lock_providers_loaded, self._lock_providers_failed
        )

    def _find_lock_providers(self):
        """Asks each connected provider itself; a provider that cannot be asked is left out."""
        found = []
        for provider in self.api_client.list_providers():
            if provider["status"] != "connected":
                continue
            try:
                if self.api_client.provider_supports_object_lock(provider["id"]):
                    found.append((provider["id"], provider["display_name"]))
            except Exception:
                continue
        return found

    def _lock_providers_loaded(self, found):
        self._lock_loading = False
        self._lock_loaded = True
        self.protect_provider.clear()
        for provider_id, name in found:
            self.protect_provider.addItem(name, provider_id)
        if found:
            self.protect_status.hide()
        else:
            self.protect_status.setText(
                "None of your connected providers has Object Lock enabled. Create a bucket with "
                "Object Lock turned on (for example at Backblaze B2), connect it under Cloud "
                "Providers, then try again. You can still back up without a locked copy."
            )
            self.protect_status.show()
        self._update_controls()

    def _lock_providers_failed(self, message):
        self._lock_loading = False
        self.protect_status.setText(message)
        self.protect_status.show()
        self._update_controls()

    def protection(self):
        """The request to send with the backup, or None if no locked copy is wanted."""
        if not self.protect_checkbox.isChecked():
            return None
        return {
            "provider_id": self.protect_provider.currentData(),
            "retention_days": self.protect_days.value(),
            "acknowledged": self.ack_checkbox.isChecked(),
        }

    def _protection_ready(self):
        """False while a locked copy is wanted but not yet fully and knowingly chosen."""
        if not self.protect_checkbox.isChecked():
            return True
        return (
            self._lock_loaded
            and self.protect_provider.currentData() is not None
            and self.ack_checkbox.isChecked()
        )

    # ---------------------------------------------------------- selection

    def paths(self):
        return [self.paths_list.item(row).text() for row in range(self.paths_list.count())]

    def add_paths(self, new_paths):
        existing = set(self.paths())
        for path in new_paths:
            if path not in existing:
                self.paths_list.addItem(path)
                existing.add(path)
        self._update_controls()

    def add_files(self):
        files, _filter = QFileDialog.getOpenFileNames(self, "Choose files to back up")
        self.add_paths(files)

    def add_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Choose a folder to back up")
        if folder:
            self.add_paths([folder])

    def remove_selected(self):
        for item in self.paths_list.selectedItems():
            self.paths_list.takeItem(self.paths_list.row(item))
        self._update_controls()

    def clear_selection(self):
        self.paths_list.clear()
        self._update_controls()

    # ---------------------------------------------------------- readiness

    def refresh(self):
        run_in_background(self._count_connected, self._readiness_loaded, self._readiness_failed)

    def _count_connected(self):
        statuses = [p["status"] for p in self.api_client.list_providers()]
        return statuses.count("connected"), statuses.count("error")

    def _readiness_loaded(self, counts):
        connected, unreachable = counts
        self._readiness_known = True
        self._ready = connected >= MIN_PROVIDERS
        if not self._ready:
            self.warning_label.setText(
                f"Connect at least {MIN_PROVIDERS} cloud providers (under Cloud Providers) "
                f"before backing up. You have {connected} connected."
            )
            self.warning_label.show()
        elif connected < SPLIT_PROVIDERS:
            self.warning_label.setText(mirroring_notice(unreachable))
            self.warning_label.show()
        else:
            self.warning_label.hide()
        self._update_controls()

    def _readiness_failed(self, message):
        self._readiness_known = True
        self._ready = False
        self.warning_label.setText(message)
        self.warning_label.show()
        self._update_controls()

    # ------------------------------------------------------------- backup

    def start_backup(self):
        name = self.name_input.text().strip()
        paths = self.paths()
        if not name:
            return self.panel.show_message("Enter a name for this backup.", ERROR_STYLE)
        if not paths:
            return self.panel.show_message("Add at least one file or folder.", ERROR_STYLE)

        protection = self.protection()
        if protection and not self._protection_ready():
            return self.panel.show_message(
                "Choose a provider for the locked copy and confirm you understand it cannot be "
                "deleted, or turn the locked copy off.",
                ERROR_STYLE,
            )

        self._busy = True
        self._update_controls()
        self.panel.start()
        run_in_background(
            lambda report: run_backup(
                self.api_client, name, paths, progress=report, protection=protection
            ),
            on_success=self._finished,
            on_error=self._failed,
            on_progress=self.panel.progress,
        )

    def _finished(self, result):
        self._busy = False
        if self.panel.show_backup_result(result):
            self.paths_list.clear()
            self.name_input.setText(default_backup_name())
        # Every locked backup needs its own deliberate confirmation.
        self.ack_checkbox.setChecked(False)
        self._update_controls()

    def _failed(self, message):
        self._busy = False
        self.panel.show_failure(message)
        self._update_controls()

    def _update_controls(self):
        idle = not self._busy
        self.name_input.setEnabled(idle)
        self.add_files_button.setEnabled(idle)
        self.add_folder_button.setEnabled(idle)
        self.remove_button.setEnabled(idle and bool(self.paths_list.selectedItems()))
        self.clear_button.setEnabled(idle and self.paths_list.count() > 0)
        for widget in (
            self.protect_checkbox,
            self.protect_provider,
            self.protect_days,
            self.ack_checkbox,
        ):
            widget.setEnabled(idle)
        self.start_button.setEnabled(
            idle and self._ready and self.paths_list.count() > 0 and self._protection_ready()
        )
