"""Application-wide theming for OpenKraken.

Provides the color palette, the dark QSS stylesheet, the small images that
stylesheet needs (check marks, chevrons, switches), per-metric graph colors,
and QPainter-drawn navigation / application / tray icons.

Nothing in this module touches hardware; it only deals with presentation.
"""

from __future__ import annotations

import logging
import math
import os
import tempfile
from pathlib import Path

from PyQt6.QtCore import QPointF, QRectF, QSize, Qt
from PyQt6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetrics,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
)
from PyQt6.QtWidgets import QApplication

_LOGGER = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# Palette                                                                      #
# --------------------------------------------------------------------------- #

#: The single source of truth for colors used across the whole GUI.
#:
#: Surfaces step up in lightness with elevation: ``bg`` (window) < ``sidebar``
#: < ``panel`` (cards) < ``panel2`` (inputs, buttons) < ``panel3`` (hover).
COLORS: dict[str, str] = {
    "bg": "#0b0c10",
    "sidebar": "#0f1016",
    "panel": "#14161d",
    "panel2": "#1c1f29",
    "panel3": "#252936",
    "border": "#232733",
    "border_strong": "#353a4a",
    "text": "#eceef3",
    "text_dim": "#9a9fad",
    "text_faint": "#676c7b",
    "accent": "#7c3aed",
    "accent_hover": "#8b5cf6",
    "accent_text": "#b9a2ff",
    "accent_soft": "#221a3d",
    "ok": "#34d399",
    "warn": "#fbbf24",
    "crit": "#ef4444",
    "cpu": "#38bdf8",
    "gpu": "#34d399",
    "liquid": "#8b5cf6",
    "pump": "#f472b6",
    "fan": "#fbbf24",
}

#: Corner radius of cards, shared by the QSS and the custom-painted widgets.
CARD_RADIUS = 12

#: Mapping of dashboard metric names to palette keys for graph series colors.
_METRIC_COLOR_KEYS: dict[str, str] = {
    "liquid_temp": "liquid",
    "cpu_temp": "cpu",
    "gpu_temp": "gpu",
    "pump_rpm": "pump",
    "fan_rpm": "fan",
    "pump_duty": "pump",
    "fan_duty": "fan",
    "cpu_load": "cpu",
    "gpu_load": "gpu",
}


def series_color(metric: str) -> QColor:
    """Return the canonical :class:`QColor` for a dashboard *metric* name.

    Unknown metrics fall back to the accent color so callers never receive an
    invalid color.
    """

    key = _METRIC_COLOR_KEYS.get(metric, "accent")
    return QColor(COLORS[key])


def ui_font(pixel_size: int, *, bold: bool = False) -> QFont:
    """The application font at ``pixel_size``, for custom-painted widgets."""

    font = QFont(QApplication.font())
    font.setPixelSize(pixel_size)
    font.setBold(bold)
    return font


# --------------------------------------------------------------------------- #
# Stylesheet images                                                            #
# --------------------------------------------------------------------------- #
#
# QSS can only draw boxes, so the check mark, the radio dot, the chevrons and
# the switch are small PNGs painted here and referenced by ``image: url(...)``.
# Each is written at 1x and 2x ("name@2x.png"), which Qt picks up on its own on
# high-density screens.


def _asset_dir() -> Path:
    """Directory the stylesheet images are written to (created on demand)."""

    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    path = Path(base) / "openkraken" / "theme"
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".write-test"
        probe.touch()
        probe.unlink()
        return path
    except OSError:
        return Path(tempfile.mkdtemp(prefix="openkraken-theme-"))


def _stroke(painter: QPainter, color: str, width: float) -> None:
    pen = QPen(QColor(color))
    pen.setWidthF(width)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)


def _draw_check(p: QPainter, w: float, h: float) -> None:
    _stroke(p, "#ffffff", 2.0)
    path = QPainterPath(QPointF(w * 0.25, h * 0.53))
    path.lineTo(w * 0.43, h * 0.70)
    path.lineTo(w * 0.76, h * 0.33)
    p.drawPath(path)


def _draw_radio_dot(p: QPainter, w: float, h: float) -> None:
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#ffffff"))
    r = w * 0.20
    p.drawEllipse(QPointF(w / 2, h / 2), r, r)


def _chevron(direction: str, color: str):
    def draw(p: QPainter, w: float, h: float) -> None:
        _stroke(p, color, 1.6)
        if direction == "down":
            pts = [(0.22, 0.38), (0.5, 0.66), (0.78, 0.38)]
        else:
            pts = [(0.22, 0.62), (0.5, 0.34), (0.78, 0.62)]
        path = QPainterPath(QPointF(w * pts[0][0], h * pts[0][1]))
        for x, y in pts[1:]:
            path.lineTo(w * x, h * y)
        p.drawPath(path)

    return draw


def _switch(on: bool, enabled: bool = True):
    def draw(p: QPainter, w: float, h: float) -> None:
        p.setPen(Qt.PenStyle.NoPen)
        track = COLORS["accent"] if on else COLORS["border_strong"]
        knob = "#ffffff" if on else COLORS["text_dim"]
        if not enabled:
            track, knob = COLORS["panel3"], COLORS["text_faint"]
        p.setBrush(QColor(track))
        p.drawRoundedRect(QRectF(0, 0, w, h), h / 2, h / 2)
        p.setBrush(QColor(knob))
        r = h / 2 - 3
        cx = w - h / 2 if on else h / 2
        p.drawEllipse(QPointF(cx, h / 2), r, r)

    return draw


#: name -> (logical width, logical height, painter callback).
_ASSETS = {
    "check": (18, 18, _draw_check),
    "radio": (18, 18, _draw_radio_dot),
    "chevron-down": (12, 12, _chevron("down", COLORS["text_dim"])),
    "chevron-up": (12, 12, _chevron("up", COLORS["text_dim"])),
    "chevron-down-dim": (12, 12, _chevron("down", COLORS["text_faint"])),
    "switch-on": (36, 20, _switch(True)),
    "switch-off": (36, 20, _switch(False)),
    "switch-on-disabled": (36, 20, _switch(True, enabled=False)),
    "switch-off-disabled": (36, 20, _switch(False, enabled=False)),
}


def _write_assets() -> dict[str, str]:
    """Paint every stylesheet image and return ``name -> url(...)`` paths."""

    directory = _asset_dir()
    urls: dict[str, str] = {}
    for name, (w, h, draw) in _ASSETS.items():
        for scale, suffix in ((1, ""), (2, "@2x")):
            pixmap = QPixmap(w * scale, h * scale)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.scale(scale, scale)
            draw(painter, float(w), float(h))
            painter.end()
            target = directory / f"{name}{suffix}.png"
            if not pixmap.save(str(target), "PNG"):
                _LOGGER.warning("could not write theme image %s", target)
        urls[name] = (directory / f"{name}.png").as_posix()
    return urls


# --------------------------------------------------------------------------- #
# Stylesheet                                                                   #
# --------------------------------------------------------------------------- #


def _build_qss(img: dict[str, str]) -> str:
    """Build the application QSS string from :data:`COLORS` and the images."""

    c = COLORS
    return f"""
    QWidget {{
        color: {c['text']};
        font-family: "Inter", "Cantarell", "Noto Sans", "Segoe UI", "DejaVu Sans", sans-serif;
        font-size: 13px;
    }}

    QMainWindow, QDialog {{
        background-color: {c['bg']};
    }}
    QMenu {{
        background-color: {c['panel2']};
        border: 1px solid {c['border_strong']};
        border-radius: 8px;
        padding: 5px;
    }}
    QMenu::item {{
        padding: 6px 22px 6px 12px;
        border-radius: 5px;
    }}
    QMenu::item:selected {{
        background-color: {c['accent']};
        color: #ffffff;
    }}
    QMenu::item:disabled {{
        color: {c['text_faint']};
    }}
    QMenu::separator {{
        height: 1px;
        background: {c['border_strong']};
        margin: 5px 6px;
    }}

    /* ---- Sidebar ----------------------------------------------------- */
    QFrame#sidebar {{
        background-color: {c['sidebar']};
        border: none;
        border-right: 1px solid {c['border']};
    }}
    QLabel#appTitle {{
        font-size: 16px;
        font-weight: 700;
    }}
    QLabel#navSection {{
        color: {c['text_faint']};
        font-size: 11px;
        font-weight: 600;
        padding-left: 12px;
    }}
    QPushButton[sidebar="true"] {{
        background-color: transparent;
        border: none;
        border-radius: 8px;
        padding: 0px 12px;
        min-height: 38px;
        max-height: 38px;
        text-align: left;
        font-size: 13px;
        font-weight: 600;
        color: {c['text_dim']};
    }}
    QPushButton[sidebar="true"]:hover {{
        background-color: {c['panel2']};
        border: none;
        color: {c['text']};
    }}
    QPushButton[sidebar="true"]:checked {{
        background-color: {c['accent_soft']};
        border: none;
        color: {c['text']};
    }}
    QFrame#connCard {{
        background-color: {c['panel']};
        border: 1px solid {c['border']};
        border-radius: 10px;
    }}
    QLabel#connDot {{
        color: {c['crit']};
        font-size: 11px;
    }}
    QLabel#connDot[connected="true"] {{
        color: {c['ok']};
    }}
    QLabel#connState {{
        font-size: 12px;
        font-weight: 600;
    }}
    QLabel#connModel {{
        color: {c['text_dim']};
        font-size: 11px;
    }}

    /* ---- Page header ------------------------------------------------- */
    QLabel#pageTitle {{
        font-size: 21px;
        font-weight: 700;
    }}
    QLabel#pageSubtitle {{
        color: {c['text_dim']};
        font-size: 13px;
    }}

    /* ---- Cards ------------------------------------------------------- */
    QFrame#Panel, QWidget#Panel, QFrame[card="true"] {{
        background-color: {c['panel']};
        border: 1px solid {c['border']};
        border-radius: {CARD_RADIUS}px;
    }}
    QGroupBox {{
        background-color: {c['panel']};
        border: 1px solid {c['border']};
        border-radius: {CARD_RADIUS}px;
        margin-top: 0px;
        padding: 40px 6px 6px 6px;
        font-size: 14px;
        font-weight: 600;
    }}
    QGroupBox::title {{
        subcontrol-origin: border;
        subcontrol-position: top left;
        left: 18px;
        top: 15px;
        padding: 0px;
        background-color: transparent;
        color: {c['text']};
    }}
    QLabel[cardTitle="true"] {{
        font-size: 14px;
        font-weight: 600;
    }}
    QLabel[fieldLabel="true"] {{
        color: {c['text_dim']};
        font-size: 12px;
        font-weight: 600;
    }}
    QFrame[divider="true"] {{
        background-color: {c['border']};
        border: none;
        max-height: 1px;
        min-height: 1px;
    }}

    QScrollArea {{
        background-color: transparent;
        border: none;
    }}
    QScrollArea > QWidget > QWidget {{
        background-color: transparent;
    }}

    QScrollBar:vertical {{
        background: transparent;
        width: 10px;
        margin: 0px;
    }}
    QScrollBar::handle:vertical {{
        background: {c['border_strong']};
        min-height: 28px;
        border-radius: 4px;
        margin: 0px 2px;
    }}
    QScrollBar::handle:vertical:hover {{
        background: {c['text_faint']};
    }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
        height: 0px;
    }}
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
        background: transparent;
    }}
    QScrollBar:horizontal {{
        background: transparent;
        height: 10px;
        margin: 0px;
    }}
    QScrollBar::handle:horizontal {{
        background: {c['border_strong']};
        min-width: 28px;
        border-radius: 4px;
        margin: 2px 0px;
    }}
    QScrollBar::handle:horizontal:hover {{
        background: {c['text_faint']};
    }}
    QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{
        width: 0px;
    }}
    QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
        background: transparent;
    }}

    /* ---- Buttons ----------------------------------------------------- */
    QPushButton {{
        background-color: {c['panel2']};
        color: {c['text']};
        border: 1px solid {c['border_strong']};
        border-radius: 8px;
        padding: 7px 16px;
        min-height: 18px;
        font-size: 13px;
        font-weight: 600;
    }}
    QPushButton:hover {{
        background-color: {c['panel3']};
        border-color: {c['text_faint']};
    }}
    QPushButton:pressed {{
        background-color: {c['panel']};
    }}
    QPushButton:checked {{
        background-color: {c['accent_soft']};
        border-color: {c['accent']};
    }}
    QPushButton:disabled {{
        background-color: {c['panel']};
        color: {c['text_faint']};
        border-color: {c['border']};
    }}
    QPushButton:focus {{
        border-color: {c['accent_hover']};
    }}
    QPushButton[primary="true"] {{
        background-color: {c['accent']};
        border-color: {c['accent']};
        color: #ffffff;
        padding: 7px 22px;
    }}
    QPushButton[primary="true"]:hover {{
        background-color: {c['accent_hover']};
        border-color: {c['accent_hover']};
    }}
    QPushButton[primary="true"]:pressed {{
        background-color: #6d2fd6;
        border-color: #6d2fd6;
    }}
    QPushButton[primary="true"]:disabled {{
        background-color: {c['panel2']};
        border-color: {c['border']};
        color: {c['text_faint']};
    }}
    QPushButton[mini="true"] {{
        padding: 0px;
        min-height: 26px;
        border-radius: 7px;
        font-size: 16px;
    }}

    /* ---- ComboBox ---------------------------------------------------- */
    QComboBox {{
        background-color: {c['panel2']};
        color: {c['text']};
        border: 1px solid {c['border_strong']};
        border-radius: 8px;
        padding: 6px 12px;
        min-height: 20px;
    }}
    QComboBox:hover {{
        border-color: {c['text_faint']};
    }}
    QComboBox:focus, QComboBox:on {{
        border-color: {c['accent_hover']};
    }}
    QComboBox:disabled {{
        color: {c['text_faint']};
        background-color: {c['panel']};
        border-color: {c['border']};
    }}
    QComboBox::drop-down {{
        subcontrol-origin: padding;
        subcontrol-position: center right;
        border: none;
        width: 30px;
    }}
    QComboBox::down-arrow {{
        image: url("{img['chevron-down']}");
        width: 12px;
        height: 12px;
    }}
    QComboBox::down-arrow:disabled {{
        image: url("{img['chevron-down-dim']}");
    }}
    QComboBox QAbstractItemView {{
        background-color: {c['panel2']};
        color: {c['text']};
        border: 1px solid {c['border_strong']};
        border-radius: 8px;
        selection-background-color: {c['accent']};
        selection-color: #ffffff;
        outline: none;
        padding: 4px;
    }}

    /* ---- Sliders ----------------------------------------------------- */
    QSlider {{
        background: transparent;
        min-height: 22px;
    }}
    QSlider::groove:horizontal {{
        height: 4px;
        background: {c['panel3']};
        border-radius: 2px;
    }}
    QSlider::sub-page:horizontal {{
        background: {c['accent']};
        border-radius: 2px;
    }}
    QSlider::handle:horizontal {{
        background: #ffffff;
        width: 16px;
        height: 16px;
        margin: -6px 0;
        border-radius: 8px;
        border: none;
    }}
    QSlider::handle:horizontal:hover {{
        background: {c['accent_text']};
    }}
    QSlider::sub-page:horizontal:disabled {{
        background: {c['border_strong']};
    }}
    QSlider::handle:horizontal:disabled {{
        background: {c['text_faint']};
    }}
    QSlider::groove:vertical {{
        width: 4px;
        background: {c['panel3']};
        border-radius: 2px;
    }}
    QSlider::add-page:vertical {{
        background: {c['accent']};
        border-radius: 2px;
    }}
    QSlider::handle:vertical {{
        background: #ffffff;
        width: 16px;
        height: 16px;
        margin: 0 -6px;
        border-radius: 8px;
        border: none;
    }}

    /* ---- Tabs -------------------------------------------------------- */
    QTabWidget::pane {{
        border: 1px solid {c['border']};
        border-radius: 8px;
        top: -1px;
    }}
    QTabBar::tab {{
        background: transparent;
        color: {c['text_dim']};
        border: none;
        border-bottom: 2px solid transparent;
        padding: 8px 16px;
        margin-right: 2px;
    }}
    QTabBar::tab:selected {{
        color: {c['text']};
        border-bottom: 2px solid {c['accent']};
    }}
    QTabBar::tab:hover {{
        color: {c['text']};
    }}

    /* ---- Line / spin inputs ------------------------------------------ */
    QLineEdit, QSpinBox, QDoubleSpinBox {{
        background-color: {c['panel2']};
        color: {c['text']};
        border: 1px solid {c['border_strong']};
        border-radius: 8px;
        padding: 5px 10px;
        min-height: 22px;
        selection-background-color: {c['accent']};
        selection-color: #ffffff;
    }}
    /* Leave room on the right for the stepper buttons so the value never sits
       under them. */
    QSpinBox, QDoubleSpinBox {{
        padding-right: 24px;
    }}
    QLineEdit:hover, QSpinBox:hover, QDoubleSpinBox:hover {{
        border-color: {c['text_faint']};
    }}
    QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus {{
        border-color: {c['accent_hover']};
    }}
    QLineEdit:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled {{
        color: {c['text_faint']};
        background-color: {c['panel']};
        border-color: {c['border']};
    }}
    QSpinBox::up-button, QDoubleSpinBox::up-button {{
        subcontrol-origin: border;
        subcontrol-position: top right;
        width: 22px;
        margin: 2px 2px 0 0;
        border: none;
        border-top-right-radius: 6px;
        background-color: transparent;
    }}
    QSpinBox::down-button, QDoubleSpinBox::down-button {{
        subcontrol-origin: border;
        subcontrol-position: bottom right;
        width: 22px;
        margin: 0 2px 2px 0;
        border: none;
        border-bottom-right-radius: 6px;
        background-color: transparent;
    }}
    QSpinBox::up-button:hover, QDoubleSpinBox::up-button:hover,
    QSpinBox::down-button:hover, QDoubleSpinBox::down-button:hover {{
        background-color: {c['panel3']};
    }}
    QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {{
        image: url("{img['chevron-up']}");
        width: 10px;
        height: 10px;
    }}
    QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {{
        image: url("{img['chevron-down']}");
        width: 10px;
        height: 10px;
    }}

    /* ---- Check / radio / switch -------------------------------------- */
    QCheckBox, QRadioButton {{
        spacing: 10px;
        color: {c['text']};
        background: transparent;
        min-height: 22px;
    }}
    QCheckBox:disabled, QRadioButton:disabled {{
        color: {c['text_faint']};
    }}
    QCheckBox::indicator, QRadioButton::indicator {{
        width: 16px;
        height: 16px;
        border: 1px solid {c['border_strong']};
        background: {c['panel2']};
    }}
    QCheckBox::indicator {{
        border-radius: 5px;
    }}
    QRadioButton::indicator {{
        border-radius: 9px;
    }}
    QCheckBox::indicator:hover, QRadioButton::indicator:hover {{
        border-color: {c['accent_hover']};
    }}
    QCheckBox::indicator:checked, QRadioButton::indicator:checked {{
        background: {c['accent']};
        border-color: {c['accent']};
    }}
    QCheckBox::indicator:checked {{
        image: url("{img['check']}");
    }}
    QRadioButton::indicator:checked {{
        image: url("{img['radio']}");
    }}
    QCheckBox::indicator:checked:disabled, QRadioButton::indicator:checked:disabled {{
        background: {c['border_strong']};
        border-color: {c['border_strong']};
    }}
    QCheckBox[switch="true"]::indicator {{
        width: 36px;
        height: 20px;
        border: none;
        border-radius: 0px;
        background: transparent;
        image: url("{img['switch-off']}");
    }}
    QCheckBox[switch="true"]::indicator:checked {{
        background: transparent;
        image: url("{img['switch-on']}");
    }}
    QCheckBox[switch="true"]::indicator:disabled {{
        image: url("{img['switch-off-disabled']}");
    }}
    QCheckBox[switch="true"]::indicator:checked:disabled {{
        background: transparent;
        image: url("{img['switch-on-disabled']}");
    }}
    /* A radio button drawn as a full-width selectable row. */
    QRadioButton[row="true"] {{
        background-color: {c['panel2']};
        border: 1px solid {c['border']};
        border-radius: 8px;
        padding: 8px 12px;
    }}
    QRadioButton[row="true"]:hover {{
        border-color: {c['border_strong']};
        background-color: {c['panel3']};
    }}
    QRadioButton[row="true"]:checked {{
        background-color: {c['accent_soft']};
        border-color: {c['accent']};
    }}

    /* ---- Tooltip ----------------------------------------------------- */
    QToolTip {{
        background-color: {c['panel3']};
        color: {c['text']};
        border: 1px solid {c['border_strong']};
        border-radius: 6px;
        padding: 5px 8px;
    }}

    /* ---- Status bar -------------------------------------------------- */
    QStatusBar {{
        background-color: {c['sidebar']};
        color: {c['text_dim']};
        border-top: 1px solid {c['border']};
        font-size: 12px;
    }}
    QStatusBar::item {{
        border: none;
    }}
    QStatusBar QLabel {{
        background: transparent;
        color: {c['text_dim']};
        font-size: 12px;
    }}

    /* ---- Labels ------------------------------------------------------ */
    QLabel {{
        background: transparent;
        color: {c['text']};
    }}
    QLabel[dim="true"], QLabel[hint="true"] {{
        color: {c['text_dim']};
        font-size: 12px;
    }}
    """


def apply_theme(app: QApplication) -> None:
    """Apply the Fusion style, a dark :class:`QPalette` and the QSS stylesheet."""

    app.setStyle("Fusion")

    palette = QPalette()
    bg = QColor(COLORS["bg"])
    panel = QColor(COLORS["panel"])
    panel2 = QColor(COLORS["panel2"])
    text = QColor(COLORS["text"])
    text_dim = QColor(COLORS["text_dim"])
    accent = QColor(COLORS["accent"])

    palette.setColor(QPalette.ColorRole.Window, bg)
    palette.setColor(QPalette.ColorRole.WindowText, text)
    palette.setColor(QPalette.ColorRole.Base, panel)
    palette.setColor(QPalette.ColorRole.AlternateBase, panel2)
    palette.setColor(QPalette.ColorRole.ToolTipBase, panel2)
    palette.setColor(QPalette.ColorRole.ToolTipText, text)
    palette.setColor(QPalette.ColorRole.Text, text)
    palette.setColor(QPalette.ColorRole.Button, panel2)
    palette.setColor(QPalette.ColorRole.ButtonText, text)
    palette.setColor(QPalette.ColorRole.BrightText, QColor("#ffffff"))
    palette.setColor(QPalette.ColorRole.Highlight, accent)
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
    palette.setColor(QPalette.ColorRole.Link, QColor(COLORS["accent_text"]))
    palette.setColor(QPalette.ColorRole.PlaceholderText, text_dim)

    disabled = QPalette.ColorGroup.Disabled
    palette.setColor(disabled, QPalette.ColorRole.Text, text_dim)
    palette.setColor(disabled, QPalette.ColorRole.WindowText, text_dim)
    palette.setColor(disabled, QPalette.ColorRole.ButtonText, text_dim)

    app.setPalette(palette)
    app.setStyleSheet(_build_qss(_write_assets()))
    _LOGGER.debug("Theme applied (Fusion + dark palette + QSS)")


# --------------------------------------------------------------------------- #
# Navigation icons                                                             #
# --------------------------------------------------------------------------- #


def _nav_dashboard(p: QPainter) -> None:
    p.drawArc(QRectF(3, 4, 14, 14), 210 * 16, -240 * 16)
    p.drawLine(QPointF(10, 11), QPointF(13.2, 7.4))


def _nav_cooling(p: QPainter) -> None:
    for i in range(3):
        angle = math.radians(60 * i)
        dx, dy = 7.2 * math.cos(angle), 7.2 * math.sin(angle)
        p.drawLine(QPointF(10 - dx, 10 - dy), QPointF(10 + dx, 10 + dy))
    for i in range(6):
        angle = math.radians(60 * i)
        tip = QPointF(10 + 7.2 * math.cos(angle), 10 + 7.2 * math.sin(angle))
        for side in (-1, 1):
            a = angle + math.pi + side * math.radians(35)
            p.drawLine(tip, QPointF(tip.x() + 2.4 * math.cos(a), tip.y() + 2.4 * math.sin(a)))


def _nav_lighting(p: QPainter) -> None:
    # The pump's light ring: LED segments around the (blank) screen.
    p.drawEllipse(QPointF(10, 10), 2.6, 2.6)
    pen = p.pen()
    thick = QPen(pen)
    thick.setWidthF(2.0)
    thick.setCapStyle(Qt.PenCapStyle.FlatCap)
    p.setPen(thick)
    segments, gap = 6, 24.0
    span = 360.0 / segments - gap
    for i in range(segments):
        start = 90.0 + gap / 2.0 + i * (span + gap)
        p.drawArc(QRectF(3.2, 3.2, 13.6, 13.6), round(start * 16), round(span * 16))
    p.setPen(pen)


def _nav_lcd(p: QPainter) -> None:
    p.drawEllipse(QPointF(10, 10), 7.2, 7.2)
    p.drawArc(QRectF(6, 6, 8, 8), 200 * 16, -220 * 16)


def _nav_settings(p: QPainter) -> None:
    for y, knob in ((5.5, 12.5), (10.0, 7.0), (14.5, 13.5)):
        p.drawLine(QPointF(3, y), QPointF(knob - 2.2, y))
        p.drawLine(QPointF(knob + 2.2, y), QPointF(17, y))
        p.drawEllipse(QPointF(knob, y), 1.9, 1.9)


_NAV_PAINTERS = {
    "dashboard": _nav_dashboard,
    "cooling": _nav_cooling,
    "lighting": _nav_lighting,
    "lcd": _nav_lcd,
    "settings": _nav_settings,
}

#: Logical size of a navigation icon.
NAV_ICON_SIZE = QSize(20, 20)


def make_nav_icon(name: str) -> QIcon:
    """Line icon for a sidebar entry: dim when idle, accent when selected."""

    draw = _NAV_PAINTERS.get(name)
    icon = QIcon()
    if draw is None:
        return icon
    for state, color in (
        (QIcon.State.Off, COLORS["text_dim"]),
        (QIcon.State.On, COLORS["accent_text"]),
    ):
        scale = 3
        pixmap = QPixmap(NAV_ICON_SIZE * scale)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.scale(scale, scale)
        _stroke(painter, color, 1.5)
        draw(painter)
        painter.end()
        pixmap.setDevicePixelRatio(scale)
        for mode in (QIcon.Mode.Normal, QIcon.Mode.Active, QIcon.Mode.Selected):
            icon.addPixmap(pixmap, mode, state)
    return icon


# --------------------------------------------------------------------------- #
# Icons                                                                        #
# --------------------------------------------------------------------------- #


def _droplet_path(rect: QRectF) -> QPainterPath:
    """Build a teardrop / water-droplet :class:`QPainterPath` inside *rect*.

    The droplet has a pointed top and a round bottom, centred horizontally.
    """

    path = QPainterPath()
    cx = rect.center().x()
    top = rect.top()
    bottom = rect.bottom()
    half_w = rect.width() / 2.0

    # Start at the pointed apex.
    path.moveTo(cx, top)
    # Right side curving out to the widest point then down into the bowl.
    path.cubicTo(
        QPointF(cx + half_w * 0.55, top + rect.height() * 0.30),
        QPointF(cx + half_w, top + rect.height() * 0.55),
        QPointF(cx + half_w, top + rect.height() * 0.68),
    )
    # Round bottom (right -> bottom -> left).
    path.cubicTo(
        QPointF(cx + half_w, bottom),
        QPointF(cx - half_w, bottom),
        QPointF(cx - half_w, top + rect.height() * 0.68),
    )
    # Left side back up to the apex.
    path.cubicTo(
        QPointF(cx - half_w, top + rect.height() * 0.55),
        QPointF(cx - half_w * 0.55, top + rect.height() * 0.30),
        QPointF(cx, top),
    )
    path.closeSubpath()
    return path


def make_app_icon() -> QIcon:
    """Return a 64 px purple droplet on a dark rounded square as the app icon."""

    size = 64
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)

    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    # Rounded dark background tile.
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QBrush(QColor(COLORS["panel2"])))
    painter.drawRoundedRect(QRectF(2, 2, size - 4, size - 4), 14, 14)

    # Filled droplet with a vertical purple gradient for a glossy look.
    drop_rect = QRectF(18, 12, size - 36, size - 22)
    grad = QLinearGradient(drop_rect.topLeft(), drop_rect.bottomLeft())
    grad.setColorAt(0.0, QColor(COLORS["accent_hover"]))
    grad.setColorAt(1.0, QColor(COLORS["accent"]))
    painter.setBrush(QBrush(grad))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawPath(_droplet_path(drop_rect))

    # A soft highlight glint.
    painter.setBrush(QBrush(QColor(255, 255, 255, 70)))
    painter.drawEllipse(QPointF(drop_rect.center().x() - 5, drop_rect.center().y() + 4), 4.0, 6.0)

    painter.end()
    return QIcon(pix)


def make_tray_icon(temp: float | None) -> QIcon:
    """Return a 64 px tray icon: a droplet outline with the integer *temp* inside.

    When *temp* is ``None`` only the droplet outline is drawn (no number).
    The text carries no unit and is sized to remain legible at panel resolution.
    """

    size = 64
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)

    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    drop_rect = QRectF(8, 4, size - 16, size - 8)
    path = _droplet_path(drop_rect)

    # Faintly fill the droplet so the outline reads on any panel colour.
    painter.setBrush(QBrush(QColor(124, 58, 237, 60)))
    pen = QPen(QColor(COLORS["accent"]))
    pen.setWidthF(4.0)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.drawPath(path)

    if temp is not None:
        text = str(int(round(temp)))
        # Choose the largest bold font that fits within the droplet's bowl.
        bowl = QRectF(
            drop_rect.left() + 4,
            drop_rect.top() + drop_rect.height() * 0.40,
            drop_rect.width() - 8,
            drop_rect.height() * 0.55,
        )
        font = QFont("DejaVu Sans")
        font.setBold(True)
        point = 34
        font.setPixelSize(point)
        fm = QFontMetrics(font)
        while point > 10 and (
            fm.horizontalAdvance(text) > bowl.width() or fm.height() > bowl.height()
        ):
            point -= 2
            font.setPixelSize(point)
            fm = QFontMetrics(font)
        painter.setFont(font)
        painter.setPen(QPen(QColor(COLORS["text"])))
        painter.drawText(bowl, int(Qt.AlignmentFlag.AlignCenter), text)

    painter.end()
    return QIcon(pix)
