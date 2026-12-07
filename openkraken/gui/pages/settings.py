"""Settings page: application preferences, device info and about box.

A form of application options (poll interval, history window, startup behaviour),
a device box (model / firmware / connection state with a *Reconnect* button) and an
about box. *Save* persists the config and pushes the new options to the engine via
``engine.update_config``. *Reconnect* calls ``engine.request_reconnect``.

The connection state label reacts to the engine's ``connection_changed`` signal and
is resilient to a disconnected device at startup.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QDoubleSpinBox,
    QFormLayout,
    QGridLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from openkraken import __version__
from openkraken.backend import updater
from openkraken.gui.theme import COLORS

if TYPE_CHECKING:  # pragma: no cover - typing only
    from openkraken.backend.engine import ControlEngine
    from openkraken.config import AppConfig

_LOGGER = logging.getLogger(__name__)

_LIQUIDCTL_URL = "https://github.com/liquidctl/liquidctl"

_DISCLAIMER = (
    "OpenKraken is an unofficial, community tool and is not affiliated with NZXT. "
    "It controls cooling hardware directly — use at your own risk."
)


class _UpdateWorker(QThread):
    """Runs an updater call off the GUI thread and reports the result."""

    checked = pyqtSignal(object)   # updater.UpdateStatus
    applied = pyqtSignal(bool, str)

    def __init__(
        self,
        mode: str,
        parent: QWidget | None = None,
        status: "updater.UpdateStatus | None" = None,
    ) -> None:
        super().__init__(parent)
        self._mode = mode  # "check" | "apply"
        self._status = status  # for "apply": carries the .deb asset url

    def run(self) -> None:  # pragma: no cover - thread body, hardware/network
        if self._mode == "check":
            self.checked.emit(updater.check_for_update())
        else:
            ok, msg = updater.apply_update(self._status)
            self.applied.emit(ok, msg)


class _UpdatePromptWorker(QThread):
    """Shows the blocking notify-send update prompt off the GUI thread.

    ``notify-send -A`` waits for the user's click (or dismissal), so it must
    not run on the GUI thread.  Emits the chosen action: "update", "open", or
    "" when dismissed/unsupported.
    """

    action = pyqtSignal(str)

    def __init__(self, status: "updater.UpdateStatus", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._status = status

    def run(self) -> None:  # pragma: no cover - thread body, desktop/network
        self.action.emit(updater.notify_update(self._status) or "")


class SettingsPage(QWidget):
    """Application settings, device status and about information."""

    def __init__(
        self,
        engine: "ControlEngine",
        config: "AppConfig",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._engine = engine
        self._config = config

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 4, 24, 20)
        root.setSpacing(12)

        # Scrollable content so the boxes never overflow / overlap on a short
        # window; the Save button stays pinned below the scroll area.
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = QWidget()
        inner = QVBoxLayout(content)
        inner.setContentsMargins(0, 0, 0, 0)
        inner.setSpacing(14)
        inner.addWidget(self._build_app_box())
        # Device and About side by side to use the horizontal space.
        columns = QHBoxLayout()
        columns.setSpacing(14)
        columns.addWidget(self._build_device_box(), stretch=1)
        columns.addWidget(self._build_about_box(), stretch=1)
        inner.addLayout(columns)
        inner.addStretch(1)
        scroll.setWidget(content)
        root.addWidget(scroll, stretch=1)

        save_row = QHBoxLayout()
        save_row.addStretch(1)
        self._save_button = QPushButton("Save")
        self._save_button.setProperty("primary", True)
        self._save_button.clicked.connect(self._save)
        save_row.addWidget(self._save_button)
        root.addLayout(save_row)

        self._load_config()
        self._refresh_device_info()

        # React to connection transitions emitted by the engine.
        try:
            self._engine.connection_changed.connect(self._on_connection_changed)
        except Exception:  # pragma: no cover - defensive against stub engines
            _LOGGER.exception("could not connect connection_changed signal")

    # ------------------------------------------------------------------ build
    def _build_app_box(self) -> QWidget:
        box = QGroupBox("Application")
        layout = QVBoxLayout(box)
        layout.setContentsMargins(12, 8, 12, 10)
        layout.setSpacing(12)

        self._poll_spin = QDoubleSpinBox()
        self._poll_spin.setMinimumWidth(120)
        self._poll_spin.setRange(0.5, 5.0)
        self._poll_spin.setSingleStep(0.5)
        self._poll_spin.setDecimals(1)
        self._poll_spin.setSuffix(" s")

        self._history_spin = QSpinBox()
        self._history_spin.setMinimumWidth(120)
        self._history_spin.setRange(60, 3600)
        self._history_spin.setSingleStep(60)
        self._history_spin.setSuffix(" s")

        # Both numbers on one line, and the switches two to a row, so the page
        # fits the default window without scrolling.
        numbers = QHBoxLayout()
        numbers.setSpacing(12)
        numbers.addWidget(QLabel("Poll interval"))
        numbers.addWidget(self._poll_spin)
        numbers.addSpacing(24)
        numbers.addWidget(QLabel("History window"))
        numbers.addWidget(self._history_spin)
        numbers.addStretch(1)
        layout.addLayout(numbers)

        divider = QFrame()
        divider.setProperty("divider", True)
        layout.addWidget(divider)

        self._start_min = QCheckBox("Start minimized")
        self._close_tray = QCheckBox("Close to tray")
        self._run_background = QCheckBox(
            "Keep running in background when closed (no tray)"
        )
        self._run_background.setToolTip(
            "Without a system tray (e.g. stock GNOME), closing the window keeps "
            "cooling/lighting active. Reopen by launching OpenKraken again. "
            "Press Ctrl+Q to quit."
        )
        self._apply_start = QCheckBox("Apply saved settings on start")

        switches = QGridLayout()
        switches.setHorizontalSpacing(32)
        switches.setVerticalSpacing(10)
        for index, switch in enumerate(
            (self._start_min, self._close_tray, self._apply_start, self._run_background)
        ):
            switch.setProperty("switch", True)
            switches.addWidget(switch, index // 2, index % 2)
        switches.setColumnStretch(0, 1)
        switches.setColumnStretch(1, 1)
        layout.addLayout(switches)

        return box

    def _build_device_box(self) -> QWidget:
        box = QGroupBox("Device")
        form = QFormLayout(box)
        form.setContentsMargins(12, 8, 12, 10)
        form.setHorizontalSpacing(18)
        form.setVerticalSpacing(10)

        self._model_label = QLabel("—")
        form.addRow("Model", self._model_label)

        self._fw_label = QLabel("—")
        form.addRow("Firmware", self._fw_label)

        self._conn_label = QLabel("Disconnected")
        form.addRow("Connection", self._conn_label)

        reconnect_row = QHBoxLayout()
        self._reconnect_button = QPushButton("Reconnect")
        self._reconnect_button.clicked.connect(self._reconnect)
        reconnect_row.addWidget(self._reconnect_button)
        reconnect_row.addStretch(1)
        form.addRow("", reconnect_row)

        return box

    def _build_about_box(self) -> QWidget:
        box = QGroupBox("About")
        layout = QVBoxLayout(box)
        layout.setContentsMargins(12, 8, 12, 10)
        layout.setSpacing(8)

        version = QLabel(f"OpenKraken v{__version__}")
        layout.addWidget(version)

        link = QLabel(
            f'Built on <a href="{_LIQUIDCTL_URL}">liquidctl</a> + PyQt6.'
        )
        link.setOpenExternalLinks(True)
        link.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        layout.addWidget(link)

        disclaimer = QLabel(_DISCLAIMER)
        disclaimer.setWordWrap(True)
        disclaimer.setProperty("hint", True)
        layout.addWidget(disclaimer)

        # --- Updates -----------------------------------------------------
        self._auto_update = QCheckBox("Check for updates on launch")
        self._auto_update.setProperty("switch", True)
        self._auto_update.setChecked(bool(getattr(self._config, "check_updates_on_start", True)))
        layout.addWidget(self._auto_update)

        update_row = QHBoxLayout()
        self._check_update_btn = QPushButton("Check for updates")
        self._check_update_btn.clicked.connect(self._check_for_updates)
        update_row.addWidget(self._check_update_btn)
        self._apply_update_btn = QPushButton("Update && Restart")
        self._apply_update_btn.clicked.connect(self._apply_update)
        self._apply_update_btn.setVisible(False)
        update_row.addWidget(self._apply_update_btn)
        update_row.addStretch(1)
        layout.addLayout(update_row)

        self._update_status = QLabel("")
        self._update_status.setWordWrap(True)
        self._update_status.setProperty("hint", True)
        layout.addWidget(self._update_status)

        self._update_worker: _UpdateWorker | None = None
        # Optional background check on launch.
        if self._auto_update.isChecked():
            self._check_for_updates(announce_only_if_available=True)

        return box

    # ------------------------------------------------------------------ updates
    def _check_for_updates(self, _checked: bool = False, *, announce_only_if_available: bool = False) -> None:
        if self._update_worker is not None and self._update_worker.isRunning():
            return
        self._announce_only = announce_only_if_available
        if not announce_only_if_available:
            self._update_status.setText("Checking GitHub for updates…")
        self._check_update_btn.setEnabled(False)
        worker = _UpdateWorker("check", self)
        worker.checked.connect(self._on_update_checked)
        worker.finished.connect(lambda: self._check_update_btn.setEnabled(True))
        self._update_worker = worker
        worker.start()

    def _on_update_checked(self, status: object) -> None:
        st: updater.UpdateStatus = status  # type: ignore[assignment]
        self._last_update_status = st
        self._apply_update_btn.setVisible(bool(st.update_available and st.can_apply))
        if getattr(self, "_announce_only", False):
            if not st.update_available:
                self._update_status.setText("")  # stay quiet on a silent launch check
                return
            # Launch check found an update: prompt with a desktop notification
            # ("Update now" / "Release notes"), Clippy-style, since the window
            # usually starts hidden and a Settings label would go unseen.
            self._update_status.setText(st.message)
            prompt = _UpdatePromptWorker(st, self)
            prompt.action.connect(self._on_update_prompt_action)
            self._update_prompt_worker = prompt
            prompt.start()
            return
        self._update_status.setText(st.message)

    def _on_update_prompt_action(self, action: str) -> None:
        if action == "update":
            self._apply_update()

    def _apply_update(self) -> None:
        if self._update_worker is not None and self._update_worker.isRunning():
            return
        self._apply_update_btn.setEnabled(False)
        self._update_status.setText("Updating…")
        worker = _UpdateWorker(
            "apply", self, status=getattr(self, "_last_update_status", None)
        )
        worker.applied.connect(self._on_update_applied)
        self._update_worker = worker
        worker.start()

    def _on_update_applied(self, ok: bool, message: str) -> None:
        self._update_status.setText(message)
        self._apply_update_btn.setEnabled(True)
        if ok:
            self._apply_update_btn.setVisible(False)
            # Restart in place so the new code is loaded (keeps the same systemd
            # unit / tray). Give the user a moment to read the message.
            window = self.window()
            restart = getattr(window, "restart_app", None)
            if callable(restart):
                from PyQt6.QtCore import QTimer

                QTimer.singleShot(1200, restart)

    # ------------------------------------------------------------------ config
    def _load_config(self) -> None:
        cfg = self._config
        self._poll_spin.setValue(min(5.0, max(0.5, float(cfg.poll_interval))))
        self._history_spin.setValue(min(3600, max(60, int(cfg.history_seconds))))
        self._start_min.setChecked(bool(cfg.start_minimized))
        self._close_tray.setChecked(bool(cfg.close_to_tray))
        self._run_background.setChecked(bool(cfg.run_in_background))
        self._apply_start.setChecked(bool(cfg.apply_on_start))

    def _refresh_device_info(self) -> None:
        device = getattr(self._engine, "device", None)
        description = getattr(device, "description", "") if device is not None else ""
        connected = bool(getattr(device, "is_connected", False)) if device else False
        firmware = getattr(device, "firmware_version", "") if device else ""

        self._model_label.setText(description or "NZXT Kraken (not detected)")
        self._fw_label.setText(firmware or "—")
        self._set_connection(connected, description)

    def _set_connection(self, connected: bool, description: str) -> None:
        if connected:
            self._conn_label.setText("Connected")
            self._conn_label.setStyleSheet(f"color: {COLORS['ok']};")
            if description:
                self._model_label.setText(description)
        else:
            self._conn_label.setText("Disconnected")
            self._conn_label.setStyleSheet(f"color: {COLORS['crit']};")

    # ------------------------------------------------------------------ slots
    def _on_connection_changed(self, connected: bool, description: str) -> None:
        self._set_connection(connected, description)
        if connected:
            device = getattr(self._engine, "device", None)
            firmware = getattr(device, "firmware_version", "") if device else ""
            if firmware:
                self._fw_label.setText(firmware)

    def _reconnect(self) -> None:
        try:
            self._engine.request_reconnect()
        except Exception:
            _LOGGER.exception("request_reconnect failed")

    def _save(self) -> None:
        cfg = self._config
        cfg.poll_interval = float(self._poll_spin.value())
        cfg.history_seconds = int(self._history_spin.value())
        cfg.start_minimized = bool(self._start_min.isChecked())
        cfg.close_to_tray = bool(self._close_tray.isChecked())
        cfg.run_in_background = bool(self._run_background.isChecked())
        cfg.apply_on_start = bool(self._apply_start.isChecked())
        cfg.check_updates_on_start = bool(self._auto_update.isChecked())

        try:
            cfg.save()
        except Exception:
            _LOGGER.exception("config.save() failed")
        try:
            self._engine.update_config(cfg)
        except Exception:
            _LOGGER.exception("engine.update_config failed")
