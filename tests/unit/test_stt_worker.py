from collections.abc import Callable
from queue import Queue
from threading import Event, Thread, get_ident
from time import monotonic, sleep

import numpy as np
import pytest

import interview_assistant.stt.worker as stt_worker
from interview_assistant.audio.models import AudioFrame, AudioSource
from interview_assistant.stt.engine import TranscriptHypothesis, TranscriptionResult
from interview_assistant.stt.worker import (
    StreamingSTTWorker,
    _CoalescingHypothesisQueue,
    _merge_transcript,
    _put_hypothesis,
)


def _wait_for(predicate: Callable[[], bool], timeout: float = 2.0) -> None:
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if predicate():
            return
        sleep(0.005)
    raise AssertionError("timed out waiting for STT worker")


def _frame(
    source: AudioSource,
    timestamp: float,
    value: float,
    duration_seconds: float,
) -> AudioFrame:
    return AudioFrame(
        source,
        timestamp,
        np.full(round(16_000 * duration_seconds), value, dtype=np.float32),
    )


def _hypothesis(
    source: AudioSource = AudioSource.SYSTEM,
    *,
    text: str = "answer",
    is_final: bool = True,
) -> TranscriptHypothesis:
    return TranscriptHypothesis(
        source=source,
        text=text,
        language="en",
        is_final=is_final,
        started_at=1.0,
        ended_at=2.0,
    )


class RecordingEngine:
    def __init__(self) -> None:
        self.calls: list[tuple[float, int, bool, int]] = []

    def transcribe(
        self,
        audio: np.ndarray,
        *,
        beam_size: int,
        condition_on_previous_text: bool,
    ) -> TranscriptionResult:
        marker = float(audio[np.flatnonzero(audio)[0]])
        self.calls.append(
            (marker, beam_size, condition_on_previous_text, get_ident())
        )
        language = "en" if marker < 0.4 else "ru"
        if marker < 0.4:
            text = "design a cache" if beam_size == 1 else "How would you design a cache?"
        else:
            text = "использую словарь" if beam_size == 1 else "Я использую словарь."
        return TranscriptionResult(text, language, 0.95)


def test_scheduler_prioritizes_system_and_decodes_only_in_background_thread() -> None:
    engine = RecordingEngine()
    worker = StreamingSTTWorker(engine=engine, partial_interval_seconds=0.5)
    caller_thread = get_ident()
    worker.submit(_frame(AudioSource.MICROPHONE, 20.0, 0.5, 0.5))
    worker.submit(_frame(AudioSource.SYSTEM, 10.0, 0.25, 0.5))

    worker.start()
    _wait_for(lambda: len(engine.calls) == 2)
    worker.stop()

    assert [call[0] for call in engine.calls] == [0.25, 0.5]
    assert all(call[1:3] == (1, False) for call in engine.calls)
    assert all(call[3] != caller_thread for call in engine.calls)


def test_scheduler_serves_microphone_while_system_queue_remains_backlogged() -> None:
    worker = StreamingSTTWorker(engine=RecordingEngine())
    for index in range(4):
        worker.submit(_frame(AudioSource.SYSTEM, float(index), 0.25, 0.1))
    worker.submit(_frame(AudioSource.MICROPHONE, 0.0, 0.5, 0.1))

    processed = []
    for _ in range(2):
        queued = worker._dequeue_next()
        assert queued is not None
        source, queue, _ = queued
        processed.append(source)
        queue.task_done()
    worker.stop()

    assert processed == [AudioSource.SYSTEM, AudioSource.MICROPHONE]


def test_source_without_more_audio_packets_still_publishes_final() -> None:
    finals = []
    worker = StreamingSTTWorker(
        engine=RecordingEngine(), silence_duration_seconds=0.05,
        on_hypothesis=lambda item: finals.append(item) if item.is_final else None,
    )
    worker.start()
    try:
        worker.submit(_frame(AudioSource.SYSTEM, 10.0, 0.25, 0.1))
        _wait_for(lambda: len(finals) == 1, timeout=0.5)
        assert finals[0].ended_at == pytest.approx(10.1)
        sleep(0.08)
        assert len(finals) == 1
    finally:
        worker.stop()


def test_idle_timeout_counts_silence_packets_already_received(monkeypatch):
    worker = StreamingSTTWorker(engine=RecordingEngine())
    worker._process_frame(_frame(AudioSource.SYSTEM, 0, 0.25, 0.2))
    worker._process_frame(_frame(AudioSource.SYSTEM, 0.2, 0, 0.4))
    worker._source_activity[AudioSource.SYSTEM] = 10.0
    monkeypatch.setattr(stt_worker, "monotonic", lambda: 10.25)
    worker._finish_idle_sources()
    assert worker.hypothesis_queue.get_nowait().is_final


def test_worker_keeps_final_source_language_and_timestamps_separate() -> None:
    engine = RecordingEngine()
    published = []
    worker = StreamingSTTWorker(
        engine=engine,
        on_hypothesis=published.append,
        hypothesis_capacity=1,
        partial_interval_seconds=0.5,
        silence_duration_seconds=0.6,
    )
    for frame in (
        _frame(AudioSource.MICROPHONE, 20.0, 0.5, 0.3),
        _frame(AudioSource.SYSTEM, 10.0, 0.25, 0.3),
        _frame(AudioSource.MICROPHONE, 20.3, 0.5, 0.3),
        _frame(AudioSource.SYSTEM, 10.3, 0.25, 0.3),
        _frame(AudioSource.MICROPHONE, 20.6, 0.0, 0.3),
        _frame(AudioSource.SYSTEM, 10.6, 0.0, 0.3),
        _frame(AudioSource.MICROPHONE, 20.9, 0.0, 0.3),
        _frame(AudioSource.SYSTEM, 10.9, 0.0, 0.3),
    ):
        worker.submit(frame)

    worker.start()
    _wait_for(lambda: len(published) == 2)
    worker.stop()

    system, microphone = published
    assert (
        system.source,
        system.text,
        system.language,
        system.is_final,
        system.started_at,
        system.ended_at,
    ) == (
        AudioSource.SYSTEM,
        "How would you design a cache?",
        "en",
        True,
        10.0,
        pytest.approx(10.6),
    )
    assert (
        microphone.source,
        microphone.text,
        microphone.language,
        microphone.is_final,
        microphone.started_at,
        microphone.ended_at,
    ) == (
        AudioSource.MICROPHONE,
        "Я использую словарь.",
        "ru",
        True,
        20.0,
        pytest.approx(20.6),
    )
    assert [(call[1], call[2]) for call in engine.calls] == [
        (1, False),
        (1, False),
        (3, False),
        (3, False),
    ]
    assert worker.hypothesis_queue.maxsize == 1
    assert worker.hypothesis_queue.qsize() == 1
    assert worker.hypothesis_queue.get_nowait() is system


def test_worker_preserves_supplied_bounded_hypothesis_queue() -> None:
    output = Queue[TranscriptHypothesis](maxsize=2)

    worker = StreamingSTTWorker(
        engine=RecordingEngine(),
        hypothesis_queue=output,
    )

    assert worker.hypothesis_queue is output


def test_worker_rejects_unbounded_supplied_hypothesis_queue() -> None:
    with pytest.raises(ValueError, match="hypothesis queue must be bounded"):
        StreamingSTTWorker(
            engine=RecordingEngine(),
            hypothesis_queue=Queue[TranscriptHypothesis](),
        )


def test_plain_hypothesis_queue_coalesces_at_capacity_without_losing_join_work() -> None:
    output = Queue[TranscriptHypothesis](maxsize=1)
    partial = _hypothesis(
        AudioSource.MICROPHONE,
        text="draft",
        is_final=False,
    )
    system_final = _hypothesis(text="retained final")
    output.put_nowait(partial)

    _put_hypothesis(output, system_final)

    assert output.qsize() == 1
    assert output.unfinished_tasks == 1
    assert output.get_nowait() is system_final
    output.task_done()
    output.join()


def test_plain_hypothesis_queue_preserves_in_flight_join_accounting() -> None:
    output = Queue[TranscriptHypothesis](maxsize=1)
    in_flight = _hypothesis(text="in flight")
    retained = _hypothesis(
        AudioSource.MICROPHONE,
        text="queued final",
    )
    output.put_nowait(in_flight)
    assert output.get_nowait() is in_flight

    _put_hypothesis(output, retained)

    join_returned = Event()

    def join_output() -> None:
        output.join()
        join_returned.set()

    joiner = Thread(target=join_output)
    joiner.start()
    assert join_returned.wait(timeout=0.05) is False
    output.task_done()
    assert join_returned.wait(timeout=0.05) is False
    assert output.get_nowait() is retained
    output.task_done()
    joiner.join(timeout=2.0)

    assert join_returned.is_set()
    assert not joiner.is_alive()


def test_worker_retains_two_source_finals_in_supplied_plain_queue() -> None:
    output = Queue[TranscriptHypothesis](maxsize=2)
    published: list[TranscriptHypothesis] = []
    worker = StreamingSTTWorker(
        engine=RecordingEngine(),
        on_hypothesis=published.append,
        hypothesis_queue=output,
        partial_interval_seconds=1.0,
        silence_duration_seconds=0.6,
    )
    for frame in (
        _frame(AudioSource.SYSTEM, 10.0, 0.25, 0.2),
        _frame(AudioSource.SYSTEM, 10.2, 0.0, 0.6),
        _frame(AudioSource.MICROPHONE, 20.0, 0.5, 0.2),
        _frame(AudioSource.MICROPHONE, 20.2, 0.0, 0.6),
    ):
        worker.submit(frame)

    worker.start()
    try:
        _wait_for(lambda: len(published) == 2)
    finally:
        worker.stop()

    assert worker.hypothesis_queue is output
    assert output.qsize() == 2
    assert output.unfinished_tasks == 2
    system_final = output.get_nowait()
    microphone_final = output.get_nowait()
    assert [system_final.source, microphone_final.source] == [
        AudioSource.SYSTEM,
        AudioSource.MICROPHONE,
    ]
    assert system_final.is_final
    assert microphone_final.is_final
    output.task_done()
    output.task_done()
    output.join()
    assert output.unfinished_tasks == 0


def test_worker_publication_notifies_consumer_on_supplied_plain_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = Queue[TranscriptHypothesis](maxsize=2)
    worker = StreamingSTTWorker(
        engine=RecordingEngine(),
        hypothesis_queue=output,
    )
    consumer_waiting = Event()
    consumed: list[TranscriptHypothesis] = []
    original_wait = output.not_empty.wait

    def observed_wait(timeout: float | None = None) -> bool:
        consumer_waiting.set()
        return original_wait(timeout)

    monkeypatch.setattr(output.not_empty, "wait", observed_wait)

    def consume_one() -> None:
        consumed.append(output.get())
        output.task_done()

    consumer = Thread(target=consume_one)
    consumer.start()
    assert consumer_waiting.wait(timeout=2.0)
    hypothesis = _hypothesis(text="wake consumer")
    try:
        worker._publish(hypothesis)
        consumer.join(timeout=0.1)
        completed_before_fallback = not consumer.is_alive()
    finally:
        if consumer.is_alive():
            with output.not_empty:
                output.not_empty.notify_all()
            consumer.join(timeout=2.0)

    assert completed_before_fallback is True
    assert not consumer.is_alive()
    assert consumed == [hypothesis]
    assert output.qsize() == 0
    assert output.unfinished_tasks == 0
    output.join()


class BlockingPublicationQueue(_CoalescingHypothesisQueue):
    def __init__(self) -> None:
        super().__init__(maxsize=1)
        self.entered = Event()
        self.release = Event()
        self.mutated_after_stop = False
        self.stop_returned: Event | None = None

    def _replace_locked(
        self,
        retained: list[TranscriptHypothesis],
        *,
        discarded_existing: int,
        incoming_retained: bool,
    ) -> None:
        self.entered.set()
        assert self.release.wait(timeout=2.0)
        assert self.stop_returned is not None
        self.mutated_after_stop = self.stop_returned.is_set()
        super()._replace_locked(
            retained,
            discarded_existing=discarded_existing,
            incoming_retained=incoming_retained,
        )


def test_stop_linearizes_with_in_progress_queue_publication() -> None:
    output = BlockingPublicationQueue()
    stop_returned = Event()
    output.stop_returned = stop_returned
    callback_after_stop: list[bool] = []
    worker = StreamingSTTWorker(
        engine=RecordingEngine(),
        on_hypothesis=lambda _: callback_after_stop.append(stop_returned.is_set()),
        hypothesis_queue=output,
    )
    publisher = Thread(target=worker._publish, args=(_hypothesis(),))
    publisher.start()
    assert output.entered.wait(timeout=2.0)

    def release_publication() -> None:
        sleep(0.05)
        output.release.set()

    releaser = Thread(target=release_publication)
    releaser.start()
    worker.stop()
    stop_returned.set()
    publisher.join(timeout=2.0)
    releaser.join(timeout=2.0)

    assert not publisher.is_alive()
    assert output.qsize() == 1
    assert output.mutated_after_stop is False
    assert callback_after_stop == [False]


def test_stop_deadline_covers_blocked_publication_and_eventual_cleanup() -> None:
    callback_entered = Event()
    release_callback = Event()
    published: list[TranscriptHypothesis] = []

    def blocking_callback(hypothesis: TranscriptHypothesis) -> None:
        published.append(hypothesis)
        callback_entered.set()
        assert release_callback.wait(timeout=2.0)

    worker = StreamingSTTWorker(
        engine=RecordingEngine(),
        on_hypothesis=blocking_callback,
        partial_interval_seconds=1.0,
        silence_duration_seconds=0.6,
    )
    worker.submit(_frame(AudioSource.SYSTEM, 0.0, 0.25, 0.2))
    worker.submit(_frame(AudioSource.SYSTEM, 0.2, 0.0, 0.6))
    worker.start()
    assert callback_entered.wait(timeout=2.0)

    stop_results: list[bool] = []
    stop_elapsed: list[float] = []
    stop_returned = Event()

    def stop_worker() -> None:
        started_at = monotonic()
        stop_results.append(worker.stop(timeout=0.02))
        stop_elapsed.append(monotonic() - started_at)
        stop_returned.set()

    stopper = Thread(target=stop_worker)
    stopper.start()
    try:
        assert stop_returned.wait(timeout=0.5)
        assert stop_results == [False]
        assert 0.01 <= stop_elapsed[0] < 0.2

        with pytest.raises(RuntimeError, match="cannot accept audio"):
            worker.submit(_frame(AudioSource.SYSTEM, 1.0, 0.25, 0.2))
        with pytest.raises(RuntimeError, match="cannot be started"):
            worker.start()

        late_publisher = Thread(
            target=worker._publish,
            args=(_hypothesis(AudioSource.MICROPHONE, text="late"),),
        )
        late_publisher.start()
        late_publisher.join(timeout=0.2)
        assert not late_publisher.is_alive()
        assert len(published) == 1
    finally:
        release_callback.set()
        stopper.join(timeout=2.0)

    _wait_for(lambda: not worker.is_running)

    assert worker.system_queue.qsize() == 0
    assert worker.system_queue.unfinished_tasks == 0
    assert all(state.started_at is None for state in worker._states.values())


def test_stop_shares_deadline_between_publication_gate_and_thread_join(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = StreamingSTTWorker(engine=RecordingEngine())
    gate_held = Event()
    release_gate = Event()
    gate_released = Event()

    def briefly_hold_publication_gate() -> None:
        with worker._publication_gate:
            gate_held.set()
            assert release_gate.wait(timeout=2.0)
        gate_released.set()

    holder = Thread(target=briefly_hold_publication_gate)
    holder.start()
    assert gate_held.wait(timeout=2.0)

    class RecordingWorkerThread:
        def __init__(self) -> None:
            self.join_timeouts: list[float | None] = []

        def join(self, timeout: float | None = None) -> None:
            self.join_timeouts.append(timeout)

        def is_alive(self) -> bool:
            return True

    recording_thread = RecordingWorkerThread()
    worker._thread = recording_thread  # type: ignore[assignment]
    monotonic_values = iter((100.0, 100.0, 100.04))
    monotonic_calls = 0

    def controlled_monotonic() -> float:
        nonlocal monotonic_calls
        monotonic_calls += 1
        if monotonic_calls == 2:
            release_gate.set()
            assert gate_released.wait(timeout=2.0)
        return next(monotonic_values)

    monkeypatch.setattr(stt_worker, "monotonic", controlled_monotonic)
    try:
        stopped = worker.stop(timeout=0.10)
    finally:
        release_gate.set()
        holder.join(timeout=2.0)

    assert not holder.is_alive()
    assert stopped is False
    assert recording_thread.join_timeouts == [pytest.approx(0.06)]
    assert monotonic_calls == 3


def test_callback_can_reentrantly_stop_worker() -> None:
    callback_returned = Event()
    worker: StreamingSTTWorker

    def stop_from_callback(_: TranscriptHypothesis) -> None:
        worker.stop()
        callback_returned.set()

    worker = StreamingSTTWorker(
        engine=RecordingEngine(),
        on_hypothesis=stop_from_callback,
    )
    publisher = Thread(target=worker._publish, args=(_hypothesis(),))
    publisher.start()
    publisher.join(timeout=2.0)

    assert callback_returned.is_set()
    assert not publisher.is_alive()


class PausingReplacementQueue(_CoalescingHypothesisQueue):
    def __init__(self) -> None:
        super().__init__(maxsize=1)
        self.pause_replacement = False
        self.replacement_started = Event()
        self.release_replacement = Event()

    def _replace_locked(
        self,
        retained: list[TranscriptHypothesis],
        *,
        discarded_existing: int,
        incoming_retained: bool,
    ) -> None:
        if self.pause_replacement:
            self.replacement_started.set()
            assert self.release_replacement.wait(timeout=2.0)
        super()._replace_locked(
            retained,
            discarded_existing=discarded_existing,
            incoming_retained=incoming_retained,
        )


def test_coalescing_replacement_cannot_let_join_return_early() -> None:
    output = PausingReplacementQueue()
    partial = _hypothesis(
        AudioSource.MICROPHONE,
        text="draft",
        is_final=False,
    )
    system_final = _hypothesis(text="retained final")
    output.put_coalesced(partial)
    output.pause_replacement = True

    publisher = Thread(target=_put_hypothesis, args=(output, system_final))
    publisher.start()
    assert output.replacement_started.wait(timeout=2.0)

    join_returned = Event()

    def join_output() -> None:
        output.join()
        join_returned.set()

    joiner = Thread(target=join_output)
    joiner.start()
    returned_before_consumption = join_returned.wait(timeout=0.05)
    output.release_replacement.set()
    publisher.join(timeout=2.0)

    retained = output.get_nowait()
    still_waiting_for_retained = not join_returned.is_set()
    output.task_done()
    joiner.join(timeout=2.0)

    assert returned_before_consumption is False
    assert retained is system_final
    assert still_waiting_for_retained is True
    assert join_returned.is_set()
    assert not publisher.is_alive()
    assert not joiner.is_alive()


class PriorityEngine:
    def __init__(self) -> None:
        self.calls = 0

    def transcribe(
        self,
        audio: np.ndarray,
        *,
        beam_size: int,
        condition_on_previous_text: bool,
    ) -> TranscriptionResult:
        assert condition_on_previous_text is False
        self.calls += 1
        marker = float(audio[np.flatnonzero(audio)[0]])
        if beam_size == 3:
            return TranscriptionResult("critical system final", "en", 0.99)
        text = "system partial" if marker < 0.4 else "microphone partial"
        return TranscriptionResult(text, "en", 0.99)


def test_microphone_partial_does_not_evict_system_final_at_capacity_one() -> None:
    engine = PriorityEngine()
    published = []
    worker = StreamingSTTWorker(
        engine=engine,
        on_hypothesis=published.append,
        hypothesis_capacity=1,
        partial_interval_seconds=0.5,
        silence_duration_seconds=0.6,
    )
    for frame in (
        _frame(AudioSource.SYSTEM, 0.0, 0.25, 0.5),
        _frame(AudioSource.SYSTEM, 0.5, 0.0, 0.6),
        _frame(AudioSource.MICROPHONE, 2.0, 0.5, 0.5),
        _frame(AudioSource.MICROPHONE, 2.5, 0.5, 0.5),
    ):
        worker.submit(frame)

    worker.start()
    _wait_for(lambda: len(published) == 2)
    worker.stop()

    retained = worker.hypothesis_queue.get_nowait()
    assert retained.source is AudioSource.SYSTEM
    assert retained.is_final
    assert retained.text == "critical system final"


class FinalFailureEngine:
    def __init__(self) -> None:
        self.error = RuntimeError("final decode failed")
        self.final_audio: list[np.ndarray] = []

    def transcribe(
        self,
        audio: np.ndarray,
        *,
        beam_size: int,
        condition_on_previous_text: bool,
    ) -> TranscriptionResult:
        assert (beam_size, condition_on_previous_text) == (3, False)
        self.final_audio.append(audio.copy())
        if len(self.final_audio) == 1:
            raise self.error
        return TranscriptionResult("fresh utterance", "en", 0.99)


def test_final_decode_error_resets_endpoint_without_silence_retries() -> None:
    engine = FinalFailureEngine()
    finals = []
    worker = StreamingSTTWorker(
        engine=engine,
        on_hypothesis=lambda item: finals.append(item) if item.is_final else None,
        partial_interval_seconds=1.0,
        silence_duration_seconds=0.6,
    )
    for frame in (
        _frame(AudioSource.SYSTEM, 0.0, 0.25, 0.2),
        _frame(AudioSource.SYSTEM, 0.2, 0.0, 0.6),
        _frame(AudioSource.SYSTEM, 0.8, 0.0, 0.6),
        _frame(AudioSource.SYSTEM, 2.0, 0.75, 0.2),
        _frame(AudioSource.SYSTEM, 2.2, 0.0, 0.6),
    ):
        worker.submit(frame)

    worker.start()
    _wait_for(lambda: worker.system_queue.unfinished_tasks == 0)
    worker.stop()

    assert worker.last_error is engine.error
    assert len(engine.final_audio) == 2
    assert np.all(engine.final_audio[1] == np.float32(0.75))
    assert [(item.text, item.started_at) for item in finals] == [
        ("fresh utterance", 2.0)
    ]


class RollingMergeEngine:
    def __init__(self) -> None:
        self.partial_calls = 0
        self.final_audio_size = 0

    def transcribe(
        self,
        audio: np.ndarray,
        *,
        beam_size: int,
        condition_on_previous_text: bool,
    ) -> TranscriptionResult:
        assert condition_on_previous_text is False
        if beam_size == 3:
            self.final_audio_size = audio.size
            return TranscriptionResult("redis for caching", "en", 0.99)
        partials = ("Use Redis.", "Use Redis. cache", "redis for")
        text = partials[self.partial_calls]
        self.partial_calls += 1
        return TranscriptionResult(text, "en", 0.99)


def test_final_merges_normalized_overlap_after_real_window_roll() -> None:
    engine = RollingMergeEngine()
    finals = []
    worker = StreamingSTTWorker(
        engine=engine,
        on_hypothesis=lambda item: finals.append(item) if item.is_final else None,
        partial_interval_seconds=0.5,
        partial_window_seconds=1.0,
        partial_overlap_seconds=0.5,
        silence_duration_seconds=0.6,
    )
    for index in range(3):
        worker.submit(_frame(AudioSource.SYSTEM, index * 0.5, 0.25, 0.5))
    worker.submit(_frame(AudioSource.SYSTEM, 1.5, 0.0, 0.6))

    worker.start()
    _wait_for(lambda: len(finals) == 1)
    worker.stop()

    assert finals[0].text == "Use Redis. for caching"
    assert engine.final_audio_size == 16_000


@pytest.mark.parametrize(
    ("tail", "expected"),
    [("gamma delta corrected", "alpha beta gamma delta corrected"), ("", "alpha beta gamma delta")],
)
def test_pruning_does_not_commit_a_draft_from_the_current_window(tail, expected):
    class Engine:
        texts = iter(
            ("alpha beta", "alpha beta gamma", "beta gamma delta", "gamma delta draft", tail)
        )

        def transcribe(self, audio, **kwargs):
            return TranscriptionResult(next(self.texts), "en", 0.99)

    published = []
    worker = StreamingSTTWorker(
        engine=Engine(), on_hypothesis=published.append, partial_window_seconds=1,
        partial_overlap_seconds=0.5, max_retained_audio_seconds=1.5,
    )
    for index in range(4):
        worker._process_frame(_frame(AudioSource.SYSTEM, index * 0.5, 0.25, 0.5))
    worker._process_frame(_frame(AudioSource.SYSTEM, 2, 0, 0.6))

    assert [item.text for item in published if item.is_final] == [expected]


class UnstableRollEngine:
    def __init__(self) -> None:
        self.partial_calls = 0

    def transcribe(
        self,
        audio: np.ndarray,
        *,
        beam_size: int,
        condition_on_previous_text: bool,
    ) -> TranscriptionResult:
        del audio
        assert condition_on_previous_text is False
        if beam_size == 3:
            return TranscriptionResult("tail wording completed", "en", 0.99)
        partials = (
            "draft early wording",
            "correct early wording",
            "tail wording",
        )
        text = partials[self.partial_calls]
        self.partial_calls += 1
        return TranscriptionResult(text, "en", 0.99)


def test_window_roll_preserves_raw_early_text_when_no_prefix_is_stable() -> None:
    finals = []
    worker = StreamingSTTWorker(
        engine=UnstableRollEngine(),
        on_hypothesis=lambda item: finals.append(item) if item.is_final else None,
        partial_interval_seconds=0.5,
        partial_window_seconds=1.0,
        partial_overlap_seconds=0.5,
        silence_duration_seconds=0.6,
    )
    for index in range(3):
        worker.submit(_frame(AudioSource.SYSTEM, index * 0.5, 0.25, 0.5))
    worker.submit(_frame(AudioSource.SYSTEM, 1.5, 0.0, 0.6))

    worker.start()
    _wait_for(lambda: len(finals) == 1)
    worker.stop()

    assert finals[0].text == "correct early wording tail wording completed"


def test_merge_matches_unicode_case_and_punctuation_without_rewriting_text() -> None:
    assert _merge_transcript("Use Straße,", "STRASSE safely") == "Use Straße, safely"


class LongRollingEngine:
    def __init__(self) -> None:
        self.partial_calls = 0
        self.final_audio_sizes: list[int] = []

    def transcribe(
        self,
        audio: np.ndarray,
        *,
        beam_size: int,
        condition_on_previous_text: bool,
    ) -> TranscriptionResult:
        assert condition_on_previous_text is False
        if beam_size == 3:
            self.final_audio_sizes.append(audio.size)
            return TranscriptionResult("eta theta iota", "en", 0.99)
        partials = (
            "alpha beta",
            "alpha beta gamma",
            "beta gamma delta",
            "gamma delta epsilon",
            "delta epsilon zeta",
            "epsilon zeta eta",
            "zeta eta theta",
            "eta theta iota",
        )
        text = partials[self.partial_calls]
        self.partial_calls += 1
        return TranscriptionResult(text, "en", 0.99)


def test_long_utterance_keeps_bounded_audio_and_complete_merged_final() -> None:
    engine = LongRollingEngine()
    finals = []
    worker = StreamingSTTWorker(
        engine=engine,
        on_hypothesis=lambda item: finals.append(item) if item.is_final else None,
        partial_interval_seconds=0.5,
        partial_window_seconds=1.0,
        partial_overlap_seconds=0.5,
        max_retained_audio_seconds=1.5,
        silence_duration_seconds=0.6,
    )
    for index in range(8):
        worker.submit(_frame(AudioSource.SYSTEM, index * 0.5, 0.25, 0.5))
    worker.submit(_frame(AudioSource.SYSTEM, 4.0, 0.0, 0.6))

    worker.start()
    _wait_for(lambda: len(finals) == 1)
    worker.stop()

    assert engine.final_audio_sizes == [pytest.approx(24_000, abs=8_000)]
    assert engine.final_audio_sizes[0] <= 24_000
    assert finals[0].text == (
        "alpha beta gamma delta epsilon zeta eta theta iota"
    )


class TimestampGapEngine:
    def __init__(self) -> None:
        self.final_markers: list[float] = []

    def transcribe(
        self,
        audio: np.ndarray,
        *,
        beam_size: int,
        condition_on_previous_text: bool,
    ) -> TranscriptionResult:
        assert (beam_size, condition_on_previous_text) == (3, False)
        marker = float(audio[0])
        self.final_markers.append(marker)
        text = "old utterance" if marker < 0.5 else "new utterance"
        return TranscriptionResult(text, "en", 0.99)


@pytest.mark.parametrize("next_start", [10.0, 0.9])
def test_timestamp_gap_and_silence_together_split_utterances(next_start) -> None:
    engine = TimestampGapEngine()
    finals = []
    worker = StreamingSTTWorker(
        engine=engine,
        on_hypothesis=lambda item: finals.append(item) if item.is_final else None,
        partial_interval_seconds=1.0,
        silence_duration_seconds=0.6,
    )
    for frame in (
        _frame(AudioSource.SYSTEM, 0.0, 0.25, 0.2),
        _frame(AudioSource.SYSTEM, 0.2, 0.0, 0.4),
        _frame(AudioSource.SYSTEM, next_start, 0.75, 0.2),
        _frame(AudioSource.SYSTEM, next_start + 0.2, 0.0, 0.6),
    ):
        worker.submit(frame)

    worker.start()
    _wait_for(lambda: worker.system_queue.unfinished_tasks == 0)
    worker.stop()

    assert engine.final_markers == [pytest.approx(0.25), pytest.approx(0.75)]
    assert [(item.text, item.started_at, item.ended_at) for item in finals] == [
        ("old utterance", 0.0, pytest.approx(0.2)),
        ("new utterance", next_start, pytest.approx(next_start + 0.2)),
    ]


class DelayedSecondPartialEngine:
    def __init__(self) -> None:
        self.calls = 0
        self.entered = Event()
        self.release = Event()

    def transcribe(
        self,
        audio: np.ndarray,
        *,
        beam_size: int,
        condition_on_previous_text: bool,
    ) -> TranscriptionResult:
        del audio
        assert (beam_size, condition_on_previous_text) == (1, False)
        self.calls += 1
        if self.calls == 1:
            return TranscriptionResult("keep this", "en", 0.99)
        self.entered.set()
        assert self.release.wait(timeout=2.0)
        return TranscriptionResult("keep this stable", "en", 0.99)


def test_timed_out_stop_eventually_cleans_up_without_late_publish() -> None:
    engine = DelayedSecondPartialEngine()
    published = []
    worker = StreamingSTTWorker(
        engine=engine,
        on_hypothesis=published.append,
        partial_interval_seconds=0.5,
    )
    for index in range(3):
        worker.submit(_frame(AudioSource.SYSTEM, index * 0.5, 0.25, 0.5))

    worker.start()
    assert engine.entered.wait(timeout=2.0)
    try:
        assert worker.stop(timeout=0.01) is False
    finally:
        engine.release.set()
    _wait_for(lambda: not worker.is_running)

    assert worker.system_queue.qsize() == 0
    assert worker.hypothesis_queue.qsize() == 0
    assert published == []
    assert all(state.started_at is None for state in worker._states.values())


class AlwaysFailingPartialEngine:
    def __init__(self) -> None:
        self.error = RuntimeError("partial decode failed")
        self.audio_sizes: list[int] = []

    def transcribe(
        self,
        audio: np.ndarray,
        *,
        beam_size: int,
        condition_on_previous_text: bool,
    ) -> TranscriptionResult:
        assert (beam_size, condition_on_previous_text) == (1, False)
        self.audio_sizes.append(audio.size)
        raise self.error


def test_partial_failures_keep_audio_bounded_without_advancing_decode_window() -> None:
    engine = AlwaysFailingPartialEngine()
    worker = StreamingSTTWorker(
        engine=engine,
        partial_interval_seconds=0.5,
        partial_window_seconds=1.0,
        partial_overlap_seconds=0.5,
        max_retained_audio_seconds=1.5,
    )
    for index in range(32):
        worker.submit(
            _frame(AudioSource.SYSTEM, index * 0.125, 0.25, 0.125)
        )

    worker.start()
    _wait_for(lambda: worker.system_queue.unfinished_tasks == 0)
    state = worker._states[AudioSource.SYSTEM]
    retained_samples = sum(chunk.size for chunk in state.chunks)

    assert engine.audio_sizes
    assert len(engine.audio_sizes) == 8
    assert retained_samples <= 24_000
    assert state.partial_window_start_sample == state.buffer_start_sample
    assert state.last_raw_partial == ""
    assert state.committed_partial == ""
    assert worker.hypothesis_queue.qsize() == 0
    assert worker.last_error is engine.error

    worker.stop()


class StablePartialEngine:
    def __init__(self) -> None:
        self.partial_calls = 0

    def transcribe(
        self,
        audio: np.ndarray,
        *,
        beam_size: int,
        condition_on_previous_text: bool,
    ) -> TranscriptionResult:
        del audio
        assert condition_on_previous_text is False
        if beam_size == 3:
            return TranscriptionResult("design a short link service", "en", 0.96)
        self.partial_calls += 1
        text = (
            "design a short link"
            if self.partial_calls == 1
            else "design a short link service"
        )
        return TranscriptionResult(text, "en", 0.96)


def test_worker_publishes_only_reconciled_partial_text() -> None:
    published = []
    worker = StreamingSTTWorker(
        engine=StablePartialEngine(),
        on_hypothesis=published.append,
        partial_interval_seconds=0.5,
        silence_duration_seconds=0.6,
    )
    for index in range(4):
        worker.submit(_frame(AudioSource.SYSTEM, index * 0.25, 0.25, 0.25))
    worker.submit(_frame(AudioSource.SYSTEM, 1.0, 0.0, 0.6))

    worker.start()
    _wait_for(lambda: len(published) == 2)
    worker.stop()

    partial, final = published
    assert (partial.text, partial.is_final) == ("design a short link", False)
    assert (final.text, final.is_final) == ("design a short link service", True)


class WindowRecordingEngine:
    def __init__(self) -> None:
        self.calls: list[tuple[int, float]] = []

    def transcribe(
        self,
        audio: np.ndarray,
        *,
        beam_size: int,
        condition_on_previous_text: bool,
    ) -> TranscriptionResult:
        assert (beam_size, condition_on_previous_text) == (1, False)
        self.calls.append((audio.size, float(audio[0])))
        return TranscriptionResult(f"partial number {len(self.calls)}", "en", 0.95)


def test_partial_decode_rolls_forward_with_eight_hundred_ms_overlap() -> None:
    engine = WindowRecordingEngine()
    worker = StreamingSTTWorker(
        engine=engine,
        partial_interval_seconds=0.5,
        partial_window_seconds=2.0,
        partial_overlap_seconds=0.8,
    )
    for index in range(7):
        worker.submit(
            _frame(AudioSource.SYSTEM, index * 0.5, (index + 1) / 10, 0.5)
        )

    worker.start()
    _wait_for(lambda: len(engine.calls) == 7)
    worker.stop()

    assert [size for size, _ in engine.calls] == [
        8_000,
        16_000,
        24_000,
        32_000,
        20_800,
        28_800,
        20_800,
    ]
    assert engine.calls[4][1] == pytest.approx(0.3)
    assert engine.calls[6][1] == pytest.approx(0.5)


class ChangingLanguageEngine:
    def __init__(self) -> None:
        self.calls = 0

    def transcribe(
        self,
        audio: np.ndarray,
        *,
        beam_size: int,
        condition_on_previous_text: bool,
    ) -> TranscriptionResult:
        del audio
        assert (beam_size, condition_on_previous_text) == (1, False)
        texts = (
            "one two",
            "one two three",
            "one two three four",
            "one two three four five",
        )
        languages = ("ru", "en", "ru", "en")
        result = TranscriptionResult(texts[self.calls], languages[self.calls], 0.95)
        self.calls += 1
        return result


def test_language_is_latched_after_one_and_a_half_seconds_of_voiced_audio() -> None:
    engine = ChangingLanguageEngine()
    published = []
    worker = StreamingSTTWorker(
        engine=engine,
        on_hypothesis=published.append,
        partial_interval_seconds=0.5,
        language_detection_seconds=1.5,
    )
    for index in range(4):
        worker.submit(_frame(AudioSource.SYSTEM, index * 0.5, 0.25, 0.5))

    worker.start()
    _wait_for(lambda: engine.calls == 4)
    worker.stop()

    assert [item.language for item in published] == ["en", "ru", "ru"]


class PreviousLanguageEngine:
    def __init__(self) -> None:
        self.calls = 0

    def transcribe(
        self,
        audio: np.ndarray,
        *,
        beam_size: int,
        condition_on_previous_text: bool,
    ) -> TranscriptionResult:
        del audio, condition_on_previous_text
        utterance = self.calls // 2
        self.calls += 1
        if utterance == 0:
            return TranscriptionResult("first answer", "en", 0.95)
        return TranscriptionResult("второй ответ", "ru", 0.40)


def test_low_confidence_new_utterance_keeps_previous_source_language() -> None:
    engine = PreviousLanguageEngine()
    finals = []
    worker = StreamingSTTWorker(
        engine=engine,
        on_hypothesis=lambda item: finals.append(item) if item.is_final else None,
        partial_interval_seconds=0.5,
        silence_duration_seconds=0.6,
        language_detection_seconds=1.5,
    )
    for frame in (
        _frame(AudioSource.SYSTEM, 0.0, 0.25, 0.6),
        _frame(AudioSource.SYSTEM, 0.6, 0.0, 0.6),
        _frame(AudioSource.SYSTEM, 2.0, 0.25, 0.6),
        _frame(AudioSource.SYSTEM, 2.6, 0.0, 0.6),
    ):
        worker.submit(frame)

    worker.start()
    _wait_for(lambda: len(finals) == 2)
    worker.stop()

    assert [item.language for item in finals] == ["en", "en"]


def test_worker_shutdown_is_idempotent_without_loading_model() -> None:
    class EngineMustNotRun:
        def transcribe(self, audio: np.ndarray, **kwargs: object) -> TranscriptionResult:
            raise AssertionError((audio, kwargs))

    worker = StreamingSTTWorker(engine=EngineMustNotRun())
    worker.start()
    worker.stop()
    worker.stop()

    assert not worker.is_running


def test_slow_decoder_defers_interim_work_but_drains_to_a_final():
    engine = RecordingEngine()
    worker = StreamingSTTWorker(engine=engine)
    worker._last_decode_seconds = 0.8
    for i in range(20):
        worker.submit(_frame(AudioSource.SYSTEM, i * 0.1, 0.2, 0.1))
    # A slow decoder with a live backlog skips the first normally due partial.
    for _ in range(6):
        frame = worker.system_queue.get_nowait()
        worker._process_frame(frame)
        worker.system_queue.task_done()
    assert not engine.calls
    worker.submit(_frame(AudioSource.SYSTEM, 2.0, 0, 0.7))
    worker.start()
    try:
        _wait_for(lambda: any(call[1] == 3 for call in engine.calls))
    finally:
        assert worker.stop()


def test_slow_decoder_keeps_only_the_overlap_when_pruning_a_live_window():
    decoded = []

    class Engine:
        def transcribe(self, audio, **kwargs):
            decoded.append(len(audio))
            return TranscriptionResult("spoken words", "en", 1)

    worker = StreamingSTTWorker(
        engine=Engine(), partial_window_seconds=2, partial_overlap_seconds=0.5,
        max_retained_audio_seconds=2.5,
    )
    for i in range(5):
        worker.submit(_frame(AudioSource.MICROPHONE, i * 0.25, 0, 0.25))
    for i in range(11):
        worker._last_decode_seconds = 0.8
        worker._process_frame(_frame(AudioSource.SYSTEM, i * 0.25, 0.25, 0.25))
    worker._process_frame(_frame(AudioSource.SYSTEM, 2.75, 0, 0.6))
    worker.stop()
    assert decoded == [24_000, 28_000]  # 1.5 s, then 1.25 s of new audio + 0.5 s overlap.


def test_decode_failure_notifies_without_flooding_or_disclosing_exception():
    notices = []
    class Unavailable:
        def transcribe(self, *args, **kwargs):
            raise RuntimeError("private diagnostic detail")
    worker = StreamingSTTWorker(engine=Unavailable(), on_decode_error=lambda: notices.append("failed"))
    for i in range(3):
        worker._process_frame(_frame(AudioSource.SYSTEM, i * 0.6, 0.2, 0.6))
    worker._process_frame(_frame(AudioSource.SYSTEM, 1.8, 0, 0.7))
    assert notices == ["failed"] and isinstance(worker.last_error, RuntimeError)
