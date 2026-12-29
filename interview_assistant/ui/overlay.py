from __future__ import annotations

import math
import re
from collections.abc import Iterable

from PyQt6.QtCore import (
    QByteArray,
    QEvent,
    QPoint,
    QRect,
    QRectF,
    QSettings,
    QSize,
    Qt,
    QTimer,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QColor,
    QCloseEvent,
    QFont,
    QIcon,
    QLinearGradient,
    QMouseEvent,
    QMoveEvent,
    QPaintEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRegion,
    QResizeEvent,
    QShowEvent,
)
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QSizePolicy,
    QStyle,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from interview_assistant.config import OverlayConfig
from interview_assistant.events import EventBus
from interview_assistant.ui.markdown import (
    SafeMarkdownBrowser,
    capture_scroll_state,
    render_safe_markdown,
    restore_scroll_state,
)
from interview_assistant.ui.theme import GRAPHITE
from interview_assistant.ui.windows_affinity import (
    AffinityApplier,
    AffinityResult,
    affinity_failure_from_exception,
    apply_capture_exclusion,
)

_LONG_UNBROKEN_TOKEN = re.compile(r"\S{65,}")

_RGB = tuple[int, int, int]
_SURFACE_TOP_RGB = GRAPHITE.surface_top
_SURFACE_BOTTOM_RGB = GRAPHITE.surface_bottom
_STATUS_CHIP_RGB: _RGB = (255, 255, 255)
_STATUS_CHIP_ALPHA = 8
_MODEL_CHIP_RGB: _RGB = (80, 222, 115)
_MODEL_CHIP_ALPHA = 12
_ANSWER_BACKGROUND_RGB: _RGB = (12, 12, 14)
_ANSWER_BACKGROUND_ALPHA = 112
_WHITE_RGB: _RGB = (255, 255, 255)
_WCAG_AA_CONTRAST = 4.5
_MINIMUM_EFFECTIVE_WINDOW_OPACITY = 0.75
_MINIMUM_CONFIGURED_OPACITY = 0.2
_DEFAULT_CONFIGURED_OPACITY = 0.88


def _effective_window_opacity(configured_opacity: float) -> float:
    bounded = min(1.0, max(_MINIMUM_CONFIGURED_OPACITY, configured_opacity))
    if bounded >= _DEFAULT_CONFIGURED_OPACITY:
        return bounded
    configured_span = _DEFAULT_CONFIGURED_OPACITY - _MINIMUM_CONFIGURED_OPACITY
    effective_span = _DEFAULT_CONFIGURED_OPACITY - _MINIMUM_EFFECTIVE_WINDOW_OPACITY
    progress = (bounded - _MINIMUM_CONFIGURED_OPACITY) / configured_span
    return _MINIMUM_EFFECTIVE_WINDOW_OPACITY + (progress * effective_span)


def _composite_rgb(
    foreground: _RGB,
    alpha: int,
    background: tuple[float, float, float],
) -> tuple[float, float, float]:
    proportion = alpha / 255
    return (
        (foreground[0] * proportion) + (background[0] * (1 - proportion)),
        (foreground[1] * proportion) + (background[1] * (1 - proportion)),
        (foreground[2] * proportion) + (background[2] * (1 - proportion)),
    )


def _relative_luminance(rgb: tuple[float, float, float]) -> float:
    def linearize(component: float) -> float:
        normalized = component / 255
        if normalized <= 0.04045:
            return normalized / 12.92
        return ((normalized + 0.055) / 1.055) ** 2.4

    red, green, blue = (linearize(component) for component in rgb)
    return (0.2126 * red) + (0.7152 * green) + (0.0722 * blue)


def _contrast_ratio(
    foreground: tuple[float, float, float],
    background: tuple[float, float, float],
) -> float:
    lighter, darker = sorted(
        (_relative_luminance(foreground), _relative_luminance(background)),
        reverse=True,
    )
    return (lighter + 0.05) / (darker + 0.05)


def _accessible_text_rgb(
    preferred: _RGB,
    backgrounds: Iterable[tuple[float, float, float]],
) -> _RGB:
    candidates = tuple(backgrounds)
    for white_mix in range(256):
        color: _RGB = (
            round(preferred[0] + ((255 - preferred[0]) * white_mix / 255)),
            round(preferred[1] + ((255 - preferred[1]) * white_mix / 255)),
            round(preferred[2] + ((255 - preferred[2]) * white_mix / 255)),
        )
        if all(
            _contrast_ratio(color, background) >= _WCAG_AA_CONTRAST for background in candidates
        ):
            return color
    return _WHITE_RGB


def _hex_color(rgb: _RGB) -> str:
    return "#{:02x}{:02x}{:02x}".format(*rgb)


def _rgba_css(rgb: _RGB, alpha: int) -> str:
    return f"rgba({rgb[0]}, {rgb[1]}, {rgb[2]}, {alpha})"


class _ElidingLabel(QLabel):
    """A plain-text label that bounds pathological tokens without losing raw state."""

    def __init__(self, text: str, parent: QWidget | None = None) -> None:
        super().__init__("", parent)
        self.full_text = ""
        self.set_full_text(text)

    def set_full_text(self, text: str) -> None:
        self.full_text = text
        self._refresh_display_text()

    def resizeEvent(self, event: QResizeEvent | None) -> None:
        super().resizeEvent(event)
        self._refresh_display_text()

    def _refresh_display_text(self) -> None:
        available_width = max(80, self.contentsRect().width())
        metrics = self.fontMetrics()

        def elide(match: re.Match[str]) -> str:
            token = match.group(0)
            if metrics.horizontalAdvance(token) <= available_width:
                return token
            return metrics.elidedText(
                token,
                Qt.TextElideMode.ElideMiddle,
                available_width,
            )

        display_text = _LONG_UNBROKEN_TOKEN.sub(elide, self.full_text)
        if self.text() != display_text:
            super().setText(display_text)


class _ShrinkingIconLabel(QLabel):
    def minimumSizeHint(self) -> QSize:
        hint = super().minimumSizeHint()
        return QSize(0, hint.height())


class _RibbonSurface(QWidget):
    corner_radius = 18

    def __init__(self, opacity: float, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.background_alpha = 0
        self.background_bottom_alpha = 0
        self.set_opacity(opacity)
        self.gradient_top_rgb = _SURFACE_TOP_RGB
        self.gradient_bottom_rgb = _SURFACE_BOTTOM_RGB
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

    def set_opacity(self, opacity: float) -> None:
        del opacity
        # Window opacity supplies the glass effect. The graphite fill itself is
        # opaque so text retains contrast over both light and dark desktops.
        self.background_alpha = 255
        self.background_bottom_alpha = 255
        self.update()

    def paintEvent(self, event: QPaintEvent | None) -> None:
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(rect, self.corner_radius, self.corner_radius)

        background = QLinearGradient(rect.topLeft(), rect.bottomRight())
        background.setColorAt(
            0.0,
            QColor(*self.gradient_top_rgb, self.background_alpha),
        )
        background.setColorAt(
            1.0,
            QColor(*self.gradient_bottom_rgb, self.background_bottom_alpha),
        )
        painter.fillPath(path, background)

        border = QColor("#50DE73") if self.property("editMode") else QColor(255, 255, 255, 56)
        painter.setPen(QPen(border, 1.0))
        painter.drawPath(path)

        edge = QLinearGradient(rect.topLeft(), rect.topRight())
        edge.setColorAt(0.0, QColor(255, 255, 255, 72))
        edge.setColorAt(0.45, QColor(255, 255, 255, 0))
        edge.setColorAt(1.0, QColor(255, 255, 255, 42))
        painter.setPen(QPen(edge, 1.0))
        painter.drawPath(path)


class _StatusDot(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._color = QColor("#34d399")
        self.setFixedSize(10, 10)

    def set_state(self, state: str) -> None:
        normalized = state.casefold()
        if "offline" in normalized or "protected" in normalized or "unavailable" in normalized:
            self._color = QColor("#fb7185")
        elif "recover" in normalized or "search" in normalized:
            self._color = QColor("#fbbf24")
        elif "paused" in normalized:
            self._color = QColor("#94a3b8")
        else:
            self._color = QColor("#34d399")
        self.update()

    def sizeHint(self) -> QSize:
        return QSize(10, 10)

    def paintEvent(self, event: QPaintEvent | None) -> None:
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self._color)
        painter.drawEllipse(QRectF(1.5, 1.5, 7.0, 7.0))


class LiquidRibbon(QMainWindow):
    affinity_changed = pyqtSignal(AffinityResult)

    GEOMETRY_KEY = "overlay/geometry"
    WAITING_QUESTION = "Waiting for a question…"
    CAPTURE_EXCLUSION_UNAVAILABLE = "Capture exclusion unavailable"
    collapsed_height = 48
    resize_margin = 8

    def __init__(
        self,
        events: EventBus,
        *,
        config: OverlayConfig | None = None,
        settings: QSettings | None = None,
        affinity_applier: AffinityApplier | None = None,
    ) -> None:
        flags = (
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowTransparentForInput
        )
        super().__init__(None, flags)
        self._events = events
        self._config = config or OverlayConfig()
        self._settings = settings
        self._affinity_applier = (
            affinity_applier if affinity_applier is not None else apply_capture_exclusion
        )
        self._affinity_result: AffinityResult | None = None
        self._affinity_hwnd: int | None = None
        self._capture_exclusion_unavailable = False
        self._state_text = "Starting"
        self._active_request_id: int | None = None
        self._last_request_id = -1
        self._render_timer = QTimer(self)
        self._render_timer.setSingleShot(True)
        self._render_timer.setInterval(75)
        self._render_timer.timeout.connect(self._render_answer)
        self._expanded_height = min(180, self._config.max_height)
        self._minimum_expanded_height = min(120, self._config.max_height)
        self.is_collapsed = False
        self.is_edit_mode = False
        self.answer_text = ""
        self.question_text = self.WAITING_QUESTION
        self.source_texts: tuple[str, ...] = ()
        self._fallback_action: str | None = None
        self._fallback_press_global: QPoint | None = None
        self._fallback_press_geometry: QRect | None = None
        self._fallback_resize_edges = Qt.Edge(0)
        self._geometry_persistence_enabled = False
        self._geometry_timer = QTimer(self)
        self._geometry_timer.setSingleShot(True)
        self._geometry_timer.setInterval(250)
        self._geometry_timer.timeout.connect(self._persist_geometry)

        self.setWindowTitle("Interview Assistant")
        self.effective_window_opacity = _effective_window_opacity(self._config.opacity)
        self.setWindowOpacity(math.ceil(self.effective_window_opacity * 255) / 255)
        self.setMinimumHeight(self._minimum_expanded_height)
        self.setMaximumHeight(self._config.max_height)
        self._build_content()
        self.setProperty("editMode", False)
        self.surface.setProperty("editMode", False)
        self._update_edit_indicator()
        self._set_default_geometry()
        self._restore_geometry()
        self._update_window_mask()
        self._geometry_persistence_enabled = True

        # All event connections are established before callers can show the window.
        events.state_changed.connect(self.show_state)
        events.answer_reset.connect(self._reset_answer)
        events.answer_finished.connect(self._finish_answer)
        events.answer_delta.connect(self.append_delta)
        events.notification.connect(self.show_notification)
        self._affinity_events_enabled = True

    @property
    def affinity_result(self) -> AffinityResult | None:
        return self._affinity_result

    def verify_capture_exclusion(self) -> AffinityResult:
        """Create the native handle and verify affinity without showing the overlay."""

        self._apply_capture_exclusion_to_current_hwnd()
        result = self._affinity_result
        if result is None:
            result = affinity_failure_from_exception(
                RuntimeError("Qt did not provide a native overlay handle")
            )
            self._affinity_result = result
            self._capture_exclusion_unavailable = True
            self._refresh_status()
        return result

    def apply_config(self, config: OverlayConfig, *, provider: str = "lmstudio") -> None:
        """Apply saved visual settings to the existing native overlay window."""

        self._config = config
        self.model_chip.setText("OpenRouter (cloud)" if provider == "openrouter" else "Local model")
        self.effective_window_opacity = _effective_window_opacity(config.opacity)
        self.setWindowOpacity(math.ceil(self.effective_window_opacity * 255) / 255)
        self.surface.set_opacity(config.opacity)
        self._minimum_expanded_height = min(120, config.max_height)
        self._expanded_height = min(
            config.max_height,
            max(self._minimum_expanded_height, self._expanded_height),
        )
        if self.is_collapsed:
            self.setMinimumHeight(self.collapsed_height)
            self.setMaximumHeight(self.collapsed_height)
            return
        self.setMinimumHeight(self._minimum_expanded_height)
        self.setMaximumHeight(config.max_height)
        self.resize(
            self.width(),
            min(config.max_height, max(self._minimum_expanded_height, self.height())),
        )
        self._adjust_height(shrink=True)

    def _update_window_mask(self) -> None:
        if self.width() <= 0 or self.height() <= 0:
            return
        path = QPainterPath()
        path.addRoundedRect(QRectF(self.rect()), 18.0, 18.0)
        self.setMask(QRegion(path.toFillPolygon().toPolygon()))

    def resizeEvent(self, event: QResizeEvent | None) -> None:
        super().resizeEvent(event)
        self._update_window_mask()
        self._schedule_geometry_persistence()

    def moveEvent(self, event: QMoveEvent | None) -> None:
        super().moveEvent(event)
        self._schedule_geometry_persistence()

    def showEvent(self, event: QShowEvent | None) -> None:
        super().showEvent(event)
        self._apply_capture_exclusion_to_current_hwnd()

    def event(self, event: QEvent | None) -> bool:
        handled = super().event(event)
        if (
            event is not None
            and event.type() == QEvent.Type.WinIdChange
            and getattr(self, "_affinity_events_enabled", False)
            and self.isVisible()
        ):
            self._apply_capture_exclusion_to_current_hwnd()
        return handled

    def _apply_capture_exclusion_to_current_hwnd(self) -> None:
        if not getattr(self, "_affinity_events_enabled", False):
            return
        hwnd = int(self.winId())
        if hwnd == 0 or hwnd == self._affinity_hwnd:
            return
        self._affinity_hwnd = hwnd
        try:
            affinity_result = self._affinity_applier(hwnd)
        except Exception as error:
            affinity_result = affinity_failure_from_exception(error)
        self._affinity_result = affinity_result
        self._capture_exclusion_unavailable = not self._affinity_result.ok
        self._refresh_status()
        self.affinity_changed.emit(self._affinity_result)

    def mark_capture_exclusion_unavailable(self) -> None:
        self._capture_exclusion_unavailable = True
        self._refresh_status()

    def set_edit_mode(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if enabled == self.is_edit_mode:
            return

        previous_mode = self.is_edit_mode
        previous_flags = self.windowFlags()
        previous_geometry = QRect(self.geometry())
        was_visible = self.isVisible()
        previous_affinity_hwnd = self._affinity_hwnd
        try:
            self.setWindowFlag(Qt.WindowType.WindowTransparentForInput, not enabled)
            self.is_edit_mode = enabled
            self.setProperty("editMode", enabled)
            self.surface.setProperty("editMode", enabled)
            self.setGeometry(previous_geometry)
            if was_visible:
                self.show()
            else:
                self.hide()
            self._update_edit_indicator()
            self._reapply_capture_exclusion(previous_affinity_hwnd)
            self._schedule_geometry_persistence()
        except Exception:
            self.setWindowFlags(previous_flags)
            self.is_edit_mode = previous_mode
            self.setProperty("editMode", previous_mode)
            self.surface.setProperty("editMode", previous_mode)
            self.setGeometry(previous_geometry)
            if was_visible:
                self.show()
            else:
                self.hide()
            self._update_edit_indicator()
            self._reapply_capture_exclusion(previous_affinity_hwnd)
            self._events.notification.emit("Unable to change overlay interaction mode.")
            self.setGeometry(previous_geometry)

    def toggle_edit_mode(self) -> None:
        self.set_edit_mode(not self.is_edit_mode)

    def _update_edit_indicator(self) -> None:
        if self.is_edit_mode:
            self.edit_mode_label.show()
        else:
            self.edit_mode_label.hide()
        self.surface.update()

    def _reapply_capture_exclusion(self, previous_hwnd: int | None) -> None:
        current_hwnd = int(self.winId())
        if current_hwnd == previous_hwnd:
            self._affinity_hwnd = None
        self._apply_capture_exclusion_to_current_hwnd()

    def _schedule_geometry_persistence(self) -> None:
        if not getattr(self, "_geometry_persistence_enabled", False) or self._settings is None:
            return
        self._geometry_timer.start()

    def _persist_geometry(self) -> None:
        if self._settings is None or not self._geometry_persistence_enabled:
            return
        self._settings.setValue(self.GEOMETRY_KEY, self.saveGeometry())
        self._settings.sync()

    def _build_content(self) -> None:
        self.surface = _RibbonSurface(self._config.opacity, self)
        self.setCentralWidget(self.surface)
        white_background = (
            float(_WHITE_RGB[0]),
            float(_WHITE_RGB[1]),
            float(_WHITE_RGB[2]),
        )
        surface_backgrounds = (
            _composite_rgb(
                self.surface.gradient_top_rgb,
                self.surface.background_alpha,
                white_background,
            ),
            _composite_rgb(
                self.surface.gradient_bottom_rgb,
                self.surface.background_bottom_alpha,
                white_background,
            ),
        )
        status_backgrounds = tuple(
            _composite_rgb(_STATUS_CHIP_RGB, _STATUS_CHIP_ALPHA, background)
            for background in surface_backgrounds
        )
        model_backgrounds = tuple(
            _composite_rgb(_MODEL_CHIP_RGB, _MODEL_CHIP_ALPHA, background)
            for background in surface_backgrounds
        )
        answer_backgrounds = tuple(
            _composite_rgb(
                _ANSWER_BACKGROUND_RGB,
                _ANSWER_BACKGROUND_ALPHA,
                background,
            )
            for background in surface_backgrounds
        )
        secondary_text = _hex_color(_accessible_text_rgb((232, 232, 234), surface_backgrounds))
        status_text = _hex_color(_accessible_text_rgb((248, 248, 250), status_backgrounds))
        model_text = _hex_color(_accessible_text_rgb((236, 248, 254), model_backgrounds))
        answer_text = _hex_color(_accessible_text_rgb((248, 248, 250), answer_backgrounds))
        control_text = _hex_color(_accessible_text_rgb((219, 234, 254), surface_backgrounds))
        self.content_layout = QVBoxLayout(self.surface)
        self.content_layout.setContentsMargins(14, 12, 14, 12)
        self.content_layout.setSpacing(8)

        font = QFont()
        font.setFamilies(["Segoe UI", "Inter", "sans-serif"])
        font.setPixelSize(13)
        self.surface.setFont(font)

        self.header_widget = QWidget(self.surface)
        header_layout = QHBoxLayout(self.header_widget)
        header_layout.setContentsMargins(0, 0, 0, 0)
        header_layout.setSpacing(7)

        self.brand_icon_label = _ShrinkingIconLabel(self.header_widget)
        self.brand_icon_label.setMaximumSize(20, 20)
        self.brand_icon_label.setSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Preferred,
        )
        self.brand_icon_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        app = QApplication.instance()
        pixmap = app.windowIcon().pixmap(20, 20) if isinstance(app, QApplication) else QPixmap()
        self.brand_icon_label.setPixmap(pixmap)
        self.brand_icon_label.setVisible(not pixmap.isNull())
        header_layout.addWidget(self.brand_icon_label)

        self.status_dot = _StatusDot(self.header_widget)
        header_layout.addWidget(self.status_dot)

        self.status_label = QLabel("Starting", self.header_widget)
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.status_label.setStyleSheet(
            f"QLabel {{ color: {status_text}; "
            f"background: {_rgba_css(_STATUS_CHIP_RGB, _STATUS_CHIP_ALPHA)}; "
            "border: 1px solid rgba(255, 255, 255, 22); border-radius: 9px; "
            "padding: 2px 7px; font-size: 12px; }"
        )
        header_layout.addWidget(self.status_label)

        self.model_chip = QLabel("Local model", self.header_widget)
        self.model_chip.setTextFormat(Qt.TextFormat.PlainText)
        self.model_chip.setStyleSheet(
            f"QLabel {{ color: {model_text}; "
            f"background: {_rgba_css(_MODEL_CHIP_RGB, _MODEL_CHIP_ALPHA)}; "
            "border: 1px solid rgba(80, 222, 115, 46); border-radius: 9px; "
            "padding: 2px 7px; }"
        )
        header_layout.addWidget(self.model_chip)

        self.edit_mode_label = QLabel("Edit mode", self.header_widget)
        self.edit_mode_label.setTextFormat(Qt.TextFormat.PlainText)
        self.edit_mode_label.setStyleSheet(
            f"QLabel {{ color: {GRAPHITE.accent}; border: 1px solid {GRAPHITE.accent}; "
            "border-radius: 9px; padding: 2px 7px; font-size: 12px; }"
        )
        self.edit_mode_label.hide()
        header_layout.addWidget(self.edit_mode_label)
        header_layout.addStretch(1)

        self.settings_button = QToolButton(self.header_widget)
        self.settings_button.setText("Settings")
        self.settings_button.setToolTip("Open Settings")
        self.settings_button.setAutoRaise(True)
        self.settings_button.clicked.connect(self._events.settings_requested.emit)
        header_layout.addWidget(self.settings_button)

        self.quit_button = QToolButton(self.header_widget)
        self.quit_button.setText("Quit")
        self.quit_button.setToolTip("Quit Interview Assistant")
        self.quit_button.setAutoRaise(True)
        self.quit_button.clicked.connect(self._events.quit_requested.emit)
        header_layout.addWidget(self.quit_button)

        self.collapse_button = QToolButton(self.header_widget)
        self.collapse_button.setText("")
        self.collapse_button.setToolTip("Collapse")
        self.collapse_button.setAutoRaise(True)
        self.collapse_button.setIcon(self._standard_icon(QStyle.StandardPixmap.SP_ArrowUp))
        self.collapse_button.setStyleSheet(
            f"QToolButton {{ color: {control_text}; border: 0; padding: 3px; }} "
            "QToolButton:hover { background: rgba(255, 255, 255, 18); border-radius: 5px; }"
        )
        self.collapse_button.clicked.connect(self.toggle_collapsed)
        header_layout.addWidget(self.collapse_button)
        self.content_layout.addWidget(self.header_widget)

        self.notification_label = QLabel("", self.surface)
        self.notification_label.setTextFormat(Qt.TextFormat.PlainText)
        self.notification_label.setWordWrap(True)
        self.notification_label.setStyleSheet(
            f"color: {status_text}; background: rgba(251, 113, 133, 28); "
            "border: 1px solid rgba(251, 113, 133, 64); border-radius: 6px; "
            "padding: 3px 6px; font-size: 11px;"
        )
        self.notification_label.hide()
        self.content_layout.addWidget(self.notification_label)

        self.body_widget = QWidget(self.surface)
        self.body_layout = QHBoxLayout(self.body_widget)
        self.body_layout.setContentsMargins(0, 0, 0, 0)
        self.body_layout.setSpacing(14)

        self.question_panel = QWidget(self.body_widget)
        self.question_layout = QVBoxLayout(self.question_panel)
        self.question_layout.setContentsMargins(0, 0, 0, 0)
        self.question_layout.setSpacing(4)
        self.question_eyebrow = QLabel("QUESTION", self.question_panel)
        self.question_eyebrow.setTextFormat(Qt.TextFormat.PlainText)
        self.question_eyebrow.setStyleSheet(f"color: {secondary_text}; font-size: 11px;")
        self.question_layout.addWidget(self.question_eyebrow)
        self.question_label = _ElidingLabel(self.question_text, self.question_panel)
        self.question_label.setTextFormat(Qt.TextFormat.PlainText)
        self.question_label.setWordWrap(True)
        self.question_label.setMinimumWidth(0)
        self.question_label.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Expanding,
        )
        self.question_label.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.question_label.setStyleSheet("color: #ffffff; font-size: 14px; font-weight: 600;")
        self.question_layout.addWidget(self.question_label, 1)
        self.body_layout.addWidget(self.question_panel)

        answer_panel = QWidget(self.body_widget)
        self.answer_layout = QVBoxLayout(answer_panel)
        self.answer_layout.setContentsMargins(0, 0, 0, 0)
        self.answer_layout.setSpacing(5)
        self.answer_browser = SafeMarkdownBrowser(answer_panel)
        answer_font = QFont(font)
        answer_font.setPixelSize(15)
        self.answer_browser.setFont(answer_font)
        self.answer_browser.setAcceptRichText(False)
        self.answer_browser.setOpenExternalLinks(False)
        self.answer_browser.setOpenLinks(False)
        self.answer_browser.setReadOnly(True)
        self.answer_browser.setUndoRedoEnabled(False)
        self.answer_browser.setFrameShape(QFrame.Shape.NoFrame)
        self.answer_browser.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.answer_browser.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.answer_browser.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        self.answer_browser.setMinimumHeight(48)
        self.answer_browser.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding,
        )
        self.answer_browser.setStyleSheet(
            f"QTextBrowser {{ color: {answer_text}; "
            f"background: {_rgba_css(_ANSWER_BACKGROUND_RGB, _ANSWER_BACKGROUND_ALPHA)}; "
            "border: 0; border-radius: 8px; padding: 3px 6px; font-size: 15px; }"
            "QScrollBar:vertical { width: 7px; background: transparent; }"
            "QScrollBar::handle:vertical { background: rgba(174, 174, 178, 90); "
            "border-radius: 3px; min-height: 18px; }"
        )
        self.answer_layout.addWidget(self.answer_browser, 1)

        self.sources_label = _ElidingLabel("Sources: —", answer_panel)
        self.sources_label.setTextFormat(Qt.TextFormat.PlainText)
        self.sources_label.setWordWrap(True)
        self.sources_label.setMinimumWidth(0)
        self.sources_label.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Preferred,
        )
        self.sources_label.setStyleSheet(f"color: {secondary_text}; font-size: 11px;")
        self.sources_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.answer_layout.addWidget(self.sources_label)
        self.body_layout.addWidget(answer_panel)
        self.body_layout.setStretch(0, 105)
        self.body_layout.setStretch(1, 170)
        self.content_layout.addWidget(self.body_widget, 1)

    def _standard_icon(self, pixmap: QStyle.StandardPixmap) -> QIcon:
        style = self.style()
        assert style is not None
        return style.standardIcon(pixmap)

    def _set_default_geometry(self) -> None:
        screen = QApplication.primaryScreen()
        if screen is None:
            self.resize(900, self._expanded_height)
            return
        available = screen.availableGeometry()
        width = max(480, available.width() - 32)
        width = min(width, available.width())
        self.setGeometry(
            available.x() + max(0, (available.width() - width) // 2),
            available.y() + 16,
            width,
            self._expanded_height,
        )

    def _restore_geometry(self) -> None:
        if self._settings is None:
            return
        value = self._settings.value(self.GEOMETRY_KEY)
        if value is None:
            return
        default_geometry = self.geometry()
        if isinstance(value, QByteArray):
            encoded = value
        elif isinstance(value, bytes):
            encoded = QByteArray(value)
        else:
            self.setGeometry(default_geometry)
            return
        if not self.restoreGeometry(encoded) or not self._geometry_is_sensible(self.geometry()):
            self.setGeometry(default_geometry)

    def _geometry_is_sensible(self, geometry: QRect) -> bool:
        if geometry.width() < 360 or geometry.height() < self.collapsed_height:
            return False
        if geometry.height() > self._config.max_height:
            return False
        for screen in QApplication.screens():
            visible = geometry.intersected(screen.availableGeometry())
            if visible.width() >= 80 and visible.height() >= 32:
                return True
        return False

    def show_state(self, state: str) -> None:
        self._state_text = state
        self._refresh_status()

    def show_notification(self, message: str) -> None:
        self.notification_label.setText(str(message))
        self.notification_label.show()
        self._adjust_height()

    def _refresh_status(self) -> None:
        status = (
            self.CAPTURE_EXCLUSION_UNAVAILABLE
            if self._capture_exclusion_unavailable
            else self._state_text
        )
        self.status_label.setText(status)
        self.status_dot.set_state(status)

    def set_question(self, question: str) -> None:
        self.question_text = str(question)
        self.question_label.set_full_text(self.question_text)
        self._adjust_height()

    def set_sources(self, sources: Iterable[str]) -> None:
        self.source_texts = tuple(str(source) for source in sources)
        value = " · ".join(self.source_texts) if self.source_texts else "—"
        self.sources_label.set_full_text(f"Sources: {value}")
        self._adjust_height()

    def clear_history(self) -> None:
        self.notification_label.clear()
        self.notification_label.hide()
        self.set_question(self.WAITING_QUESTION)
        self.set_sources(())
        self.clear_answer()

    def clear_answer(self) -> None:
        self._render_timer.stop()
        self._active_request_id = None
        self.answer_text = ""
        self.answer_browser.clear()
        self._adjust_height(shrink=True)

    def _reset_answer(self, request_id: int) -> None:
        if request_id <= self._last_request_id:
            return
        self._last_request_id = request_id
        self._render_timer.stop()
        self._active_request_id = request_id
        self.answer_text = ""
        self.answer_browser.clear()
        self._adjust_height(shrink=True)

    def append_delta(self, request_id: int, delta: str) -> None:
        if request_id != self._active_request_id:
            return
        first = not self.answer_text
        self.answer_text += delta
        if first:
            self._render_answer()
        elif not self._render_timer.isActive():
            self._render_timer.start()

    def _finish_answer(self, request_id: int) -> None:
        if request_id == self._active_request_id and self._render_timer.isActive():
            self._render_timer.stop()
            self._render_answer()

    def _render_answer(self) -> None:
        scroll_state = capture_scroll_state(self.answer_browser)
        render_safe_markdown(
            self.answer_browser,
            self.answer_text,
            preserve_scroll=False,
        )
        self._adjust_height()
        restore_scroll_state(self.answer_browser, scroll_state)

    def toggle_collapsed(self) -> None:
        if self.is_collapsed:
            self.is_collapsed = False
            self.setMinimumHeight(self._minimum_expanded_height)
            self.setMaximumHeight(self._config.max_height)
            self.body_widget.show()
            restored = max(self._minimum_expanded_height, self._expanded_height)
            self.resize(self.width(), min(self._config.max_height, restored))
            self.collapse_button.setIcon(self._standard_icon(QStyle.StandardPixmap.SP_ArrowUp))
            self.collapse_button.setToolTip("Collapse")
            self._adjust_height()
            return

        self._expanded_height = max(self._minimum_expanded_height, self.height())
        self.is_collapsed = True
        self.body_widget.hide()
        self.setMinimumHeight(self.collapsed_height)
        self.setMaximumHeight(self.collapsed_height)
        self.resize(self.width(), self.collapsed_height)
        self.collapse_button.setIcon(self._standard_icon(QStyle.StandardPixmap.SP_ArrowDown))
        self.collapse_button.setToolTip("Expand")

    def _adjust_height(self, *, shrink: bool = False) -> None:
        if self.is_collapsed:
            return
        document = self.answer_browser.document()
        viewport = self.answer_browser.viewport()
        assert document is not None
        assert viewport is not None
        body_width = max(320, self.width() - 28 - self.body_layout.spacing())
        estimated_question_width = max(
            120,
            math.floor(body_width * 105 / 275) - 12,
        )
        estimated_answer_width = math.floor(body_width * 170 / 275) - 12
        text_width = max(160, viewport.width() - 4, estimated_answer_width)
        document.setTextWidth(text_width)
        layout = document.documentLayout()
        assert layout is not None
        document_height = math.ceil(layout.documentSize().height())
        margins = self.content_layout.contentsMargins()
        frame_height = margins.top() + margins.bottom()
        frame_height += self.header_widget.sizeHint().height()
        frame_height += self.content_layout.spacing()
        question_margins = self.question_layout.contentsMargins()
        question_height = question_margins.top() + question_margins.bottom()
        question_height += self.question_eyebrow.sizeHint().height()
        question_height += self.question_layout.spacing()
        question_height += self.question_label.heightForWidth(estimated_question_width)
        answer_margins = self.answer_layout.contentsMargins()
        answer_height = answer_margins.top() + answer_margins.bottom()
        answer_height += document_height
        answer_height += self.sources_label.heightForWidth(estimated_answer_width)
        answer_height += self.answer_layout.spacing()
        body_height = max(question_height, answer_height)
        target = min(
            self._config.max_height,
            max(self._minimum_expanded_height, frame_height + body_height + 4),
        )
        if shrink or target > self.height():
            self.resize(self.width(), target)

    def _resize_edges_at(self, position: QPoint) -> Qt.Edge:
        edges = Qt.Edge(0)
        if position.x() <= self.resize_margin:
            edges |= Qt.Edge.LeftEdge
        elif position.x() >= self.width() - self.resize_margin:
            edges |= Qt.Edge.RightEdge
        if position.y() <= self.resize_margin:
            edges |= Qt.Edge.TopEdge
        elif position.y() >= self.height() - self.resize_margin:
            edges |= Qt.Edge.BottomEdge
        return edges

    def _try_start_system_move(self) -> bool:
        handle = self.windowHandle()
        if handle is None:
            return False
        try:
            return bool(handle.startSystemMove())
        except (AttributeError, RuntimeError):
            return False

    def _try_start_system_resize(self, edges: Qt.Edge) -> bool:
        handle = self.windowHandle()
        if handle is None:
            return False
        try:
            return bool(handle.startSystemResize(edges))
        except (AttributeError, RuntimeError):
            return False

    def _start_fallback(self, action: str, event: QMouseEvent, edges: Qt.Edge) -> None:
        self._fallback_action = action
        self._fallback_press_global = event.globalPosition().toPoint()
        self._fallback_press_geometry = self.geometry()
        self._fallback_resize_edges = edges
        event.accept()

    def mousePressEvent(self, event: QMouseEvent | None) -> None:
        if event is None:
            super().mousePressEvent(event)
            return
        if not self.is_edit_mode:
            event.ignore()
            return
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        edges = self._resize_edges_at(event.position().toPoint())
        if edges:
            if self._try_start_system_resize(edges):
                event.accept()
                return
            self._start_fallback("resize", event, edges)
            return
        if event.position().y() <= 48:
            if self._try_start_system_move():
                event.accept()
                return
            self._start_fallback("move", event, Qt.Edge(0))
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent | None) -> None:
        if event is None:
            super().mouseMoveEvent(event)
            return
        if not self.is_edit_mode:
            event.ignore()
            return
        if (
            self._fallback_action is None
            or self._fallback_press_global is None
            or self._fallback_press_geometry is None
            or not (event.buttons() & Qt.MouseButton.LeftButton)
        ):
            super().mouseMoveEvent(event)
            return
        delta = event.globalPosition().toPoint() - self._fallback_press_global
        if self._fallback_action == "move":
            self.move(self._fallback_press_geometry.topLeft() + delta)
            event.accept()
            return
        self._apply_fallback_resize(delta)
        event.accept()

    def _apply_fallback_resize(self, delta: QPoint) -> None:
        original = self._fallback_press_geometry
        if original is None:
            return
        left = original.left()
        top = original.top()
        right = original.right()
        bottom = original.bottom()
        minimum_width = min(480, original.width())
        minimum_height = (
            self.collapsed_height if self.is_collapsed else self._minimum_expanded_height
        )

        if self._fallback_resize_edges & Qt.Edge.LeftEdge:
            left = min(original.left() + delta.x(), right - minimum_width + 1)
        elif self._fallback_resize_edges & Qt.Edge.RightEdge:
            right = max(original.right() + delta.x(), left + minimum_width - 1)

        if self._fallback_resize_edges & Qt.Edge.TopEdge:
            proposed_top = min(original.top() + delta.y(), bottom - minimum_height + 1)
            top = max(proposed_top, bottom - self._config.max_height + 1)
        elif self._fallback_resize_edges & Qt.Edge.BottomEdge:
            proposed_bottom = max(original.bottom() + delta.y(), top + minimum_height - 1)
            bottom = min(proposed_bottom, top + self._config.max_height - 1)

        self.setGeometry(QRect(QPoint(left, top), QPoint(right, bottom)))

    def mouseReleaseEvent(self, event: QMouseEvent | None) -> None:
        self._fallback_action = None
        self._fallback_press_global = None
        self._fallback_press_geometry = None
        self._fallback_resize_edges = Qt.Edge(0)
        if event is not None and not self.is_edit_mode:
            event.ignore()
            return
        super().mouseReleaseEvent(event)

    def closeEvent(self, event: QCloseEvent | None) -> None:
        self._geometry_timer.stop()
        self._persist_geometry()
        super().closeEvent(event)
