import interview_assistant.ui.theme as theme
from PyQt6.QtWidgets import QWidget

from interview_assistant.ui.theme import (
    GRAPHITE,
    apply_native_dark_title_bar,
    graphite_stylesheet,
)


def test_graphite_theme_exposes_approved_brand_tokens() -> None:
    assert GRAPHITE.accent == "#50DE73"
    assert GRAPHITE.surface_top == (52, 54, 58)
    assert GRAPHITE.surface_bottom == (37, 38, 42)
    assert GRAPHITE.text_primary == "#F8FAF9"


def test_application_stylesheet_covers_controls_and_semantic_states() -> None:
    source = graphite_stylesheet()

    for selector in (
        "QMainWindow",
        "QListWidget",
        "QComboBox",
        "QLineEdit",
        "QPushButton",
        "QTableWidget",
        "QScrollBar",
    ):
        assert selector in source

    assert "#50DE73" in source
    assert '[readinessStatus="warning"]' in source
    assert '[readinessStatus="error"]' in source


def test_dark_title_bar_is_a_safe_noop_off_windows(monkeypatch, qtbot) -> None:
    widget = QWidget()
    qtbot.addWidget(widget)
    monkeypatch.setattr(theme.sys, "platform", "linux")

    assert not apply_native_dark_title_bar(widget)


def test_speech_preparation_has_contrast_and_keeps_the_failure_reason(qapp, qtbot, tmp_path, monkeypatch):
    import sys
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QLabel, QPushButton
    from interview_assistant.ui import hardware_setup

    error = "Preparation failed. Whisper model: The download server returned HTTP 403."
    monkeypatch.setattr(hardware_setup, "executable_args",
                        lambda *_: [sys.executable, "-c", f"print({error!r}); raise SystemExit(1)"])
    original = qapp.styleSheet()
    qapp.setStyleSheet(graphite_stylesheet())
    observed = {}

    def inspect():
        dialog = qapp.activeModalWidget()
        if dialog is None:
            return
        label = dialog.findChild(QLabel)
        if dialog.findChild(QPushButton).text() == "Back to Audio":
            observed["text"] = label.text()
            observed["foreground"] = label.palette().windowText().color().name()
            observed["background"] = dialog.palette().window().color().name()
            dialog.reject()

    timer = QTimer()
    timer.timeout.connect(inspect)
    timer.start(10)
    timeout = QTimer()
    timeout.setSingleShot(True)
    timeout.timeout.connect(lambda: qapp.activeModalWidget().reject())
    timeout.start(5000)
    try:
        assert not hardware_setup.prepare_dialog(tmp_path / "config.yaml", model="base")
    finally:
        timer.stop()
        timeout.stop()
        qapp.setStyleSheet(original)
    assert observed == {"text": error, "foreground": GRAPHITE.text_primary.lower(),
                        "background": GRAPHITE.surface_deep.lower()}


def test_status_color_maps_readiness_semantics_with_safe_fallback() -> None:
    assert theme.status_color("ready") == "#50DE73"
    assert theme.status_color("warning") == "#F2C66D"
    assert theme.status_color("failed") == "#FB7185"
    assert theme.status_color("error") == "#FB7185"
    assert theme.status_color("unknown") == "#F8FAF9"
