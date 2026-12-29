from __future__ import annotations

import sys
from collections.abc import Callable
from itertools import permutations
from threading import Event, Thread
from types import SimpleNamespace

import pytest
from PyQt6.QtCore import QEvent, QTimer, Qt
from PyQt6.QtGui import QKeyEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QWidget

from interview_assistant.events import EventBus
from interview_assistant.ui.hotkey_recorder import HotkeyRecorder
from interview_assistant.utils.hotkeys import (
    DEFAULT_HOTKEY_BINDINGS,
    HotkeyAction,
    HotkeyChord,
    HotkeyManager,
    normalize_bindings,
)

DEFAULT_BINDINGS = {action.value: chord for action, chord in DEFAULT_HOTKEY_BINDINGS.items()}


class FakeListener:
    def __init__(
        self,
        on_press: Callable[[object], None],
        on_release: Callable[[object], None],
    ) -> None:
        self.on_press = on_press
        self.on_release = on_release
        self.start_calls = 0
        self.stop_calls = 0
        self.join_calls = 0

    def start(self) -> None:
        self.start_calls += 1

    def stop(self) -> None:
        self.stop_calls += 1

    def join(self, timeout: float | None = None) -> None:
        del timeout
        self.join_calls += 1


class ListenerFactory:
    def __init__(self) -> None:
        self.listeners: list[FakeListener] = []

    def __call__(
        self,
        *,
        on_press: Callable[[object], None],
        on_release: Callable[[object], None],
    ) -> FakeListener:
        listener = FakeListener(on_press, on_release)
        self.listeners.append(listener)
        return listener


def test_default_hotkeys_cover_every_action_once() -> None:
    assert set(DEFAULT_HOTKEY_BINDINGS) == set(HotkeyAction)
    assert len(set(DEFAULT_HOTKEY_BINDINGS.values())) == len(HotkeyAction)
    assert DEFAULT_HOTKEY_BINDINGS[HotkeyAction.OVERLAY_INTERACTION] == "ctrl+shift+i"


@pytest.fixture
def recorder(qtbot):
    parent = QWidget()
    qtbot.addWidget(parent)
    yield HotkeyRecorder(parent, "Pause")


def test_recorder_cancel_through_native_window_keeps_original_binding(recorder) -> None:
    def cancel():
        point = recorder.cancel.mapTo(recorder, recorder.cancel.rect().center())
        QTest.mouseClick(recorder.windowHandle(), Qt.MouseButton.LeftButton, pos=point)
        if recorder.isVisible():
            recorder.accept()

    QTimer.singleShot(0, cancel)
    assert recorder.record() == ""
    assert recorder.result() == recorder.DialogCode.Rejected


def test_recorder_keeps_modifiers_held_before_opening(recorder) -> None:
    def type_key():
        for kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            event = QKeyEvent(kind, Qt.Key.Key_P, Qt.KeyboardModifier.ControlModifier)
            QApplication.sendEvent(recorder, event)
        if recorder.isVisible():
            recorder.reject()

    QTimer.singleShot(0, type_key)
    assert recorder.record() == "ctrl+p"


@pytest.fixture
def windows_input(monkeypatch):
    if sys.platform != "win32":
        pytest.skip("Windows pynput backend")
    import ctypes
    from pynput import keyboard, mouse  # type: ignore[import-untyped]

    down: set[int] = set()
    monkeypatch.setattr(ctypes.windll.user32, "GetAsyncKeyState", lambda vk: 0x8000 if vk in down else 0)
    # Drive pynput's native callbacks without installing any system-wide hooks.
    listeners: list = []
    for listener in (keyboard.Listener, mouse.Listener):
        monkeypatch.setattr(listener, "start", lambda self: listeners.append(self))
        monkeypatch.setattr(listener, "wait", lambda self: None)

    def press(vk):
        listeners[0]._event_filter(0x100, SimpleNamespace(vkCode=vk))
        down.add(vk)
        listeners[0]._process(0x100, vk)

    def release(vk):
        down.remove(vk)
        listeners[0]._process(0x101, vk)

    return press, release, down, listeners


@pytest.mark.parametrize("keys,expected", [
    (((Qt.Key.Key_F8, 0x77), (Qt.Key.Key_Control, 0xA2), (Qt.Key.Key_Shift, 0xA0)),
     ("f8", "ctrl+f8", "ctrl+shift+f8")),
    (((Qt.Key.Key_A, 0x41), (Qt.Key.Key_B, 0x42), (Qt.Key.Key_C, 0x43)),
     ("a", "a+b", "a+b+c")),
    (((Qt.Key.Key_J, 0x4A), (Qt.Key.Key_Alt, 0xA4), (Qt.Key.Key_Control, 0xA2)),
     ("j", "alt+j", "ctrl+alt+j")),
])
def test_custom_shortcuts_from_recording_to_windows_events(qtbot, tmp_path, windows_input, keys, expected):
    from interview_assistant.config import AppConfig
    from tests.unit.test_settings import _window

    path = tmp_path / "settings.yaml"
    (tmp_path / ".env").touch()
    window, binding, _, _ = _window(qtbot, tmp_path)
    window.navigation_list.setCurrentRow(window.page_stack.indexOf(window.hotkeys_page))
    window.show()
    actions = (HotkeyAction.PAUSE, HotkeyAction.SCREENSHOT, HotkeyAction.FORCE_REQUEST)
    for size, action in enumerate(actions, 1):
        def record(chord=keys[:size]):
            dialog = QApplication.activeModalWidget()
            for kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
                for key, vk in chord:
                    event = QKeyEvent(kind, key, Qt.KeyboardModifier.NoModifier, 0, vk, 0)
                    QApplication.sendEvent(dialog, event)
            if dialog.isVisible():
                dialog.reject()

        QTimer.singleShot(0, record)
        window.hotkey_edits[action].click()
        assert window.hotkey_edits[action].binding == expected[size - 1]
    assert window.save()
    binding.config.save(path)
    loaded = AppConfig.load(path).hotkeys.as_bindings()
    assert tuple(loaded[action] for action in actions) == expected

    bus, received = EventBus(), []
    bus.pause_toggled.connect(lambda: received.append(1))
    bus.screenshot_requested.connect(lambda: received.append(2))
    bus.force_request.connect(lambda: received.append(3))
    press, release, _, _ = windows_input
    manager = HotkeyManager(bus, loaded)
    manager.start()
    try:
        for size in (1, 2, 3):
            for pressed in permutations(keys[:size]):
                for released in permutations(keys[:size]):
                    received.clear()
                    for _, vk in (*pressed, pressed[-1]):  # Include a key repeat.
                        press(vk)
                    for _, vk in released:
                        release(vk)
                    assert received == [size], (pressed, released)
    finally:
        manager.stop()


def test_overlay_interaction_hotkey_emits_the_matching_signal() -> None:
    events = EventBus()
    received: list[str] = []
    events.overlay_interaction_toggled.connect(lambda: received.append("interaction"))
    factory = ListenerFactory()
    manager = HotkeyManager(
        events,
        {HotkeyAction.OVERLAY_INTERACTION: "ctrl+alt+f8"},
        listener_factory=factory,
    )
    manager.start()

    listener = factory.listeners[0]
    listener.on_press("Key.ctrl_l")
    listener.on_press("Key.alt_l")
    listener.on_press("Key.f8")

    assert received == ["interaction"]
    manager.stop()


def test_chord_has_stable_portable_text() -> None:
    chord = HotkeyChord.parse("Shift + Control + I")

    assert chord.to_portable_text() == "ctrl+shift+i"


def test_windows_missed_release_does_not_block_defaults_or_live_rebind(windows_input) -> None:
    from pynput import mouse  # type: ignore[import-untyped]

    press, _, down, listeners = windows_input
    bus = EventBus()
    received = []
    bus.pause_toggled.connect(lambda: received.append("pause"))
    manager = HotkeyManager(bus, DEFAULT_BINDINGS)
    manager.start()
    try:
        _, ms = listeners
        press(0x5B)  # Win+L followed by releases on another desktop.
        press(0x4C)
        down.clear()
        press(0xA2)
        press(0xA0)
        press(0x50)
        press(0x50)
        assert received == ["pause"]
        manager.update_bindings({**DEFAULT_BINDINGS, "pause": "alt+mouse_x2"})
        down.clear()
        ms.on_click(1, 1, mouse.Button.left, True, False)
        press(0xA4)
        ms.on_click(1, 1, mouse.Button.x2, True, False)
        assert received == ["pause", "pause"]
    finally:
        manager.stop()


@pytest.mark.parametrize("character", ["\x13", "ы", "Ы", None])
def test_windows_screenshot_uses_virtual_key_when_character_is_transformed(
    monkeypatch, character,
) -> None:
    # pynput's Windows translator returns char and the original VK together.
    monkeypatch.setattr(
        "interview_assistant.utils.hotkeys.sys", SimpleNamespace(platform="win32"),
        raising=False,
    )
    events = EventBus()
    received: list[str] = []
    events.screenshot_requested.connect(lambda: received.append("screenshot"))
    factory = ListenerFactory()
    manager = HotkeyManager(
        events, DEFAULT_BINDINGS, listener_factory=factory,
    )
    manager.start()
    try:
        listener = factory.listeners[0]
        listener.on_press("Key.ctrl_l")
        listener.on_press("Key.shift_l")
        key = SimpleNamespace(char=character, vk=0x53, is_dead=False, _scan=0x1F)
        listener.on_press(key)
        listener.on_press(key)
        assert received == ["screenshot"]

        # Releasing Ctrl/Shift first changes the translated character on keyup.
        listener.on_release("Key.shift_l")
        listener.on_release("Key.ctrl_l")
        listener.on_release(SimpleNamespace(char="s", vk=0x53, is_dead=False, _scan=0x1F))
        listener.on_press("Key.ctrl_l")
        listener.on_press("Key.shift_l")
        listener.on_press(key)
        assert received == ["screenshot", "screenshot"]
    finally:
        manager.stop()


@pytest.mark.parametrize("binding", ["ctrl+shift+1", "ctrl+shift+!"])
def test_windows_shifted_digit_preserves_virtual_and_literal_bindings(monkeypatch, binding) -> None:
    monkeypatch.setattr(
        "interview_assistant.utils.hotkeys.sys", SimpleNamespace(platform="win32"),
        raising=False,
    )
    events = EventBus()
    received: list[str] = []
    events.pause_toggled.connect(lambda: received.append("pause"))
    factory = ListenerFactory()
    manager = HotkeyManager(
        events, {HotkeyAction.PAUSE: binding}, listener_factory=factory,
    )
    manager.start()
    try:
        listener = factory.listeners[0]
        listener.on_press("Key.ctrl_l")
        listener.on_press("Key.shift_l")
        listener.on_press(SimpleNamespace(char="!", vk=0x31, is_dead=False, _scan=0x02))
        assert received == ["pause"]
    finally:
        manager.stop()


@pytest.mark.parametrize(
    "platform, vk", [("linux", 0x53), ("darwin", 0x53), ("win32", None), ("win32", 0x53)],
)
def test_virtual_key_mapping_preserves_explicit_character_bindings(
    monkeypatch, platform, vk,
) -> None:
    monkeypatch.setattr(
        "interview_assistant.utils.hotkeys.sys", SimpleNamespace(platform=platform),
        raising=False,
    )
    events = EventBus()
    received: list[str] = []
    events.pause_toggled.connect(lambda: received.append("pause"))
    factory = ListenerFactory()
    manager = HotkeyManager(
        events, {HotkeyAction.PAUSE: "ctrl+ы"}, listener_factory=factory,
    )
    manager.start()
    try:
        listener = factory.listeners[0]
        listener.on_press("Key.ctrl_l")
        listener.on_press(SimpleNamespace(char="ы", vk=vk, is_dead=False))
        assert received == ["pause"]
    finally:
        manager.stop()


def test_normalize_bindings_rejects_cross_action_collision() -> None:
    with pytest.raises(ValueError, match="Duplicate hotkey"):
        normalize_bindings(
            {
                HotkeyAction.FORCE_REQUEST: "ctrl+shift+x",
                HotkeyAction.SCREENSHOT: "control+shift+x",
            }
        )


def test_chord_normalizes_left_right_modifiers_and_distinguishes_function_keys() -> None:
    left = HotkeyChord.parse("Ctrl_L + Alt_R + F10")
    right = HotkeyChord.parse("control+alt+f10")

    assert left == right
    assert left.keys == frozenset({"ctrl", "alt", "f10"})
    assert HotkeyChord.parse("ctrl+alt+f10") != HotkeyChord.parse("ctrl+alt+f11")


@pytest.mark.parametrize(
    "invalid",
    [
        "",
        "unknown_button",
        "a+a",
        "mouse_x9",
        "ctrl++a",
        "ctrl+control+a",
    ],
)
def test_chord_rejects_missing_or_multiple_final_keys(invalid: str) -> None:
    with pytest.raises(ValueError):
        HotkeyChord.parse(invalid)


def test_duplicate_update_is_rejected_transactionally() -> None:
    events = EventBus()
    manager = HotkeyManager(
        events,
        {
            HotkeyAction.FORCE_REQUEST: "ctrl+alt+f10",
            HotkeyAction.SCREENSHOT: "ctrl+alt+f11",
        },
        listener_factory=ListenerFactory(),
    )
    original = manager.bindings

    with pytest.raises(ValueError, match="Duplicate hotkey"):
        manager.update_bindings(
            {
                HotkeyAction.FORCE_REQUEST: "ctrl+alt+f12",
                HotkeyAction.SCREENSHOT: "control+alt+f12",
            }
        )

    assert manager.bindings == original


def test_hotkey_auto_repeat_is_suppressed_until_final_key_release(qtbot) -> None:
    del qtbot
    events = EventBus()
    received: list[str] = []
    events.force_request.connect(lambda: received.append("force"))
    factory = ListenerFactory()
    manager = HotkeyManager(
        events,
        {HotkeyAction.FORCE_REQUEST: "ctrl+alt+f10"},
        listener_factory=factory,
    )
    manager.start()
    listener = factory.listeners[0]

    listener.on_press("Key.ctrl_l")
    listener.on_press("Key.alt_r")
    listener.on_press("Key.f10")
    listener.on_press("Key.f10")
    assert received == ["force"]

    listener.on_release("Key.f10")
    listener.on_press("Key.f10")
    assert received == ["force", "force"]


def test_releasing_one_physical_modifier_side_keeps_other_side_pressed(qtbot) -> None:
    del qtbot
    events = EventBus()
    received: list[str] = []
    events.pause_toggled.connect(lambda: received.append("pause"))
    factory = ListenerFactory()
    manager = HotkeyManager(
        events,
        {HotkeyAction.PAUSE: "ctrl+p"},
        listener_factory=factory,
    )
    manager.start()
    listener = factory.listeners[0]

    listener.on_press("Key.ctrl_l")
    listener.on_press("Key.ctrl_r")
    listener.on_release("Key.ctrl_l")
    listener.on_press("p")

    assert received == ["pause"]
    manager.stop()


def test_all_actions_emit_only_their_event_bus_signal(qtbot) -> None:
    del qtbot
    events = EventBus()
    received: list[str] = []
    signal_names = {
        HotkeyAction.FORCE_REQUEST: "force_request",
        HotkeyAction.SCREENSHOT: "screenshot_requested",
        HotkeyAction.PAUSE: "pause_toggled",
        HotkeyAction.OVERLAY_VISIBILITY: "overlay_visibility_toggled",
        HotkeyAction.OVERLAY_INTERACTION: "overlay_interaction_toggled",
        HotkeyAction.FORCED_WEB_SEARCH: "forced_search_requested",
        HotkeyAction.CLEAR_ANSWER: "answer_clear_requested",
    }
    for action, signal_name in signal_names.items():
        getattr(events, signal_name).connect(lambda name=signal_name: received.append(name))

    factory = ListenerFactory()
    bindings = {
        action.value: f"ctrl+alt+f{index}"
        for index, action in enumerate(signal_names, start=7)
    }
    manager = HotkeyManager(events, bindings, listener_factory=factory)
    manager.start()
    listener = factory.listeners[0]
    listener.on_press("Key.ctrl_r")
    listener.on_press("Key.alt_l")
    for index, expected in enumerate(signal_names.values(), start=7):
        listener.on_press(f"Key.f{index}")
        listener.on_release(f"Key.f{index}")
        assert received[-1] == expected

    assert received == list(signal_names.values())


def test_mouse_and_keyboard_chords_share_one_runtime_state():
    events = EventBus()
    calls = []
    events.screenshot_requested.connect(lambda: calls.append("single"))
    events.pause_toggled.connect(lambda: calls.append("mixed"))
    factory = ListenerFactory()
    manager = HotkeyManager(events, {"screenshot": "mouse_x1", "pause": "a+mouse_x1"},
                            listener_factory=factory)
    manager.start()
    listener = factory.listeners[0]
    listener.on_press("mouse_x1")
    assert not calls
    listener.on_press("a")
    listener.on_press("a")
    listener.on_release("mouse_x1")
    listener.on_release("a")
    listener.on_press("mouse_x1")
    listener.on_release("mouse_x1")
    manager.stop()
    assert calls == ["mixed", "single"]


def test_second_physical_control_does_not_toggle_pause_twice():
    bus, factory = EventBus(), ListenerFactory()
    calls = []
    bus.pause_toggled.connect(lambda: calls.append("pause"))
    manager = HotkeyManager(bus, {"pause": "ctrl+p"}, listener_factory=factory)
    manager.start()
    keys = factory.listeners[0]
    for key in ("Key.ctrl_l", "p", "Key.ctrl_r"):
        keys.on_press(key)
    keys.on_release("Key.ctrl_l")
    keys.on_release("p")
    assert calls == ["pause"]
    keys.on_press("p")
    assert calls == ["pause", "pause"]
    manager.stop()


def test_listener_lifecycle_is_idempotent_and_can_restart() -> None:
    factory = ListenerFactory()
    manager = HotkeyManager(
        EventBus(),
        {HotkeyAction.PAUSE: "ctrl+alt+p"},
        listener_factory=factory,
    )

    manager.start()
    manager.start()
    assert len(factory.listeners) == 1
    assert factory.listeners[0].start_calls == 1
    assert manager.is_running

    manager.stop()
    manager.stop()
    assert factory.listeners[0].stop_calls == 1
    assert factory.listeners[0].join_calls == 1
    assert not manager.is_running

    manager.start()
    assert len(factory.listeners) == 2
    assert manager.is_running
    manager.stop()


def test_stale_listener_callbacks_are_inert_after_stop_and_restart(qtbot) -> None:
    del qtbot
    factory = ListenerFactory()
    events = EventBus()
    received: list[str] = []
    events.pause_toggled.connect(lambda: received.append("pause"))
    manager = HotkeyManager(
        events,
        {HotkeyAction.PAUSE: "ctrl+p"},
        listener_factory=factory,
    )
    manager.start()
    old_listener = factory.listeners[0]
    manager.stop()
    manager.start()
    new_listener = factory.listeners[1]

    old_listener.on_press("Key.ctrl_l")
    old_listener.on_press("p")
    assert received == []
    new_listener.on_press("Key.ctrl_r")
    new_listener.on_press("p")
    assert received == ["pause"]
    manager.stop()


def test_start_failure_rolls_back_and_best_effort_cleans_partial_listener() -> None:
    class FailingStartListener(FakeListener):
        def start(self) -> None:
            super().start()
            raise RuntimeError("hook failed")

    listener: FailingStartListener | None = None

    def factory(*, on_press, on_release) -> FailingStartListener:
        nonlocal listener
        listener = FailingStartListener(on_press, on_release)
        return listener

    manager = HotkeyManager(
        EventBus(),
        {HotkeyAction.PAUSE: "ctrl+p"},
        listener_factory=factory,
    )

    with pytest.raises(RuntimeError, match="hook failed"):
        manager.start()

    assert listener is not None
    assert listener.stop_calls == 1
    assert listener.join_calls == 1
    assert not manager.is_running


def test_stop_joins_even_when_listener_stop_raises() -> None:
    class FailingStopListener(FakeListener):
        def stop(self) -> None:
            super().stop()
            raise RuntimeError("stop failed")

    listener: FailingStopListener | None = None

    def factory(*, on_press, on_release) -> FailingStopListener:
        nonlocal listener
        listener = FailingStopListener(on_press, on_release)
        return listener

    manager = HotkeyManager(
        EventBus(),
        {HotkeyAction.PAUSE: "ctrl+p"},
        listener_factory=factory,
    )
    manager.start()

    with pytest.raises(RuntimeError, match="stop failed"):
        manager.stop()

    assert listener is not None
    assert listener.join_calls == 1
    assert not manager.is_running


def test_stop_waits_for_inflight_signal_emission_to_finish() -> None:
    emit_entered = Event()
    release_emit = Event()
    listener_stopped = Event()
    stop_returned = Event()
    timeline: list[str] = []

    class BlockingSignal:
        def emit(self) -> None:
            emit_entered.set()
            assert release_emit.wait(1.0)
            timeline.append("emitted")

    class BlockingEvents:
        pause_toggled = BlockingSignal()

    class ObservableStopListener(FakeListener):
        def stop(self) -> None:
            super().stop()
            listener_stopped.set()

    def factory(*, on_press, on_release) -> ObservableStopListener:
        return ObservableStopListener(on_press, on_release)

    manager = HotkeyManager(
        BlockingEvents(),  # type: ignore[arg-type]
        {HotkeyAction.PAUSE: "ctrl+p"},
        listener_factory=factory,
    )
    manager.start()
    listener = manager._listener
    assert isinstance(listener, ObservableStopListener)
    listener.on_press("Key.ctrl_l")

    callback_thread = Thread(target=listener.on_press, args=("p",))
    callback_thread.start()
    assert emit_entered.wait(1.0)

    def stop_manager() -> None:
        manager.stop()
        timeline.append("stopped")
        stop_returned.set()

    stop_thread = Thread(target=stop_manager)
    stop_thread.start()
    assert listener_stopped.wait(1.0)
    returned_before_emit_finished = stop_returned.is_set()

    release_emit.set()
    callback_thread.join(1.0)
    stop_thread.join(1.0)

    assert not callback_thread.is_alive()
    assert not stop_thread.is_alive()
    assert not returned_before_emit_finished
    assert timeline == ["emitted", "stopped"]
    assert not manager.is_running


def test_external_stop_and_reentrant_emitter_stop_do_not_deadlock() -> None:
    emit_entered = Event()
    release_reentrant_stop = Event()
    listener_stopped = Event()
    reentrant_stop_returned = Event()
    manager: HotkeyManager

    class ReentrantSignal:
        def emit(self) -> None:
            emit_entered.set()
            assert release_reentrant_stop.wait(1.0)
            manager.stop()
            reentrant_stop_returned.set()

    class ReentrantEvents:
        pause_toggled = ReentrantSignal()

    class ObservableStopListener(FakeListener):
        def stop(self) -> None:
            super().stop()
            listener_stopped.set()

    def factory(*, on_press, on_release) -> ObservableStopListener:
        return ObservableStopListener(on_press, on_release)

    manager = HotkeyManager(
        ReentrantEvents(),  # type: ignore[arg-type]
        {HotkeyAction.PAUSE: "ctrl+p"},
        listener_factory=factory,
    )
    manager.start()
    listener = manager._listener
    assert isinstance(listener, ObservableStopListener)
    listener.on_press("Key.ctrl_l")
    callback_thread = Thread(target=listener.on_press, args=("p",), daemon=True)
    callback_thread.start()
    assert emit_entered.wait(1.0)

    stop_thread = Thread(target=manager.stop, daemon=True)
    stop_thread.start()
    assert listener_stopped.wait(1.0)
    release_reentrant_stop.set()
    callback_thread.join(0.5)
    stop_thread.join(0.5)

    assert reentrant_stop_returned.is_set()
    assert not callback_thread.is_alive()
    assert not stop_thread.is_alive()
    assert not manager.is_running


def test_reentrant_emitter_stop_keeps_barrier_visible_to_external_stop() -> None:
    reentrant_stop_returned = Event()
    release_emit = Event()
    external_stop_started = Event()
    external_stop_returned = Event()
    manager: HotkeyManager

    class ReentrantBlockingSignal:
        def emit(self) -> None:
            manager.stop()
            reentrant_stop_returned.set()
            assert release_emit.wait(1.0)

    class ReentrantEvents:
        pause_toggled = ReentrantBlockingSignal()

    factory = ListenerFactory()
    manager = HotkeyManager(
        ReentrantEvents(),  # type: ignore[arg-type]
        {HotkeyAction.PAUSE: "ctrl+p"},
        listener_factory=factory,
    )
    manager.start()
    listener = factory.listeners[0]
    listener.on_press("Key.ctrl_l")
    callback_thread = Thread(target=listener.on_press, args=("p",), daemon=True)
    callback_thread.start()
    assert reentrant_stop_returned.wait(1.0)

    def stop_externally() -> None:
        external_stop_started.set()
        manager.stop()
        external_stop_returned.set()

    external_thread = Thread(target=stop_externally, daemon=True)
    external_thread.start()
    assert external_stop_started.wait(1.0)
    returned_before_emit_finished = external_stop_returned.wait(0.05)

    release_emit.set()
    callback_thread.join(0.5)
    external_thread.join(0.5)

    assert not returned_before_emit_finished
    assert external_stop_returned.is_set()
    assert not callback_thread.is_alive()
    assert not external_thread.is_alive()
    assert not manager.is_running


def test_start_waits_until_stop_drain_is_fully_finalized() -> None:
    emit_entered = Event()
    release_emit = Event()
    listener_stopped = Event()
    second_factory_called = Event()

    class BlockingSignal:
        def emit(self) -> None:
            emit_entered.set()
            assert release_emit.wait(1.0)

    class BlockingEvents:
        pause_toggled = BlockingSignal()

    class ObservableStopListener(FakeListener):
        def stop(self) -> None:
            super().stop()
            listener_stopped.set()

    listeners: list[ObservableStopListener] = []

    def factory(*, on_press, on_release) -> ObservableStopListener:
        listener = ObservableStopListener(on_press, on_release)
        listeners.append(listener)
        if len(listeners) == 2:
            second_factory_called.set()
        return listener

    manager = HotkeyManager(
        BlockingEvents(),  # type: ignore[arg-type]
        {HotkeyAction.PAUSE: "ctrl+p"},
        listener_factory=factory,
    )
    manager.start()
    first_listener = listeners[0]
    first_listener.on_press("Key.ctrl_l")
    callback_thread = Thread(target=first_listener.on_press, args=("p",), daemon=True)
    callback_thread.start()
    assert emit_entered.wait(1.0)

    stop_thread = Thread(target=manager.stop, daemon=True)
    stop_thread.start()
    assert listener_stopped.wait(1.0)
    start_thread = Thread(target=manager.start, daemon=True)
    start_thread.start()
    restarted_before_emit_finished = second_factory_called.wait(0.05)

    release_emit.set()
    callback_thread.join(0.5)
    stop_thread.join(0.5)
    start_thread.join(0.5)

    assert not restarted_before_emit_finished
    assert second_factory_called.is_set()
    assert not callback_thread.is_alive()
    assert not stop_thread.is_alive()
    assert not start_thread.is_alive()
    assert manager.is_running
    manager.stop()


def test_start_failure_cleanup_does_not_deadlock_reentrant_emitter_stop() -> None:
    emit_entered = Event()
    release_reentrant_stop = Event()
    reentrant_stop_returned = Event()
    manager: HotkeyManager

    class ReentrantSignal:
        def emit(self) -> None:
            emit_entered.set()
            assert release_reentrant_stop.wait(1.0)
            manager.stop()
            reentrant_stop_returned.set()

    class ReentrantEvents:
        pause_toggled = ReentrantSignal()

    class FailingStartListener(FakeListener):
        callback_thread: Thread | None = None

        def start(self) -> None:
            super().start()

            def emit_hotkey() -> None:
                self.on_press("Key.ctrl_l")
                self.on_press("p")

            self.callback_thread = Thread(target=emit_hotkey, daemon=True)
            self.callback_thread.start()
            assert emit_entered.wait(1.0)
            release_reentrant_stop.set()
            raise RuntimeError("start exploded")

        def join(self, timeout: float | None = None) -> None:
            super().join(timeout)
            assert self.callback_thread is not None
            self.callback_thread.join(timeout)

    listener: FailingStartListener | None = None

    def factory(*, on_press, on_release) -> FailingStartListener:
        nonlocal listener
        listener = FailingStartListener(on_press, on_release)
        return listener

    manager = HotkeyManager(
        ReentrantEvents(),  # type: ignore[arg-type]
        {HotkeyAction.PAUSE: "ctrl+p"},
        listener_factory=factory,
    )

    with pytest.raises(RuntimeError, match="start exploded"):
        manager.start()

    assert listener is not None
    assert listener.callback_thread is not None
    assert not listener.callback_thread.is_alive()
    assert reentrant_stop_returned.is_set()
    assert listener.stop_calls == 1
    assert listener.join_calls == 1
    assert not manager.is_running
