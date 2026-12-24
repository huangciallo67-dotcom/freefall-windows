"""End-to-end endpoint tests. Substitute the audio device and ASR, not the VAD."""
from concurrent.futures import ThreadPoolExecutor
import queue
from threading import Event
from types import SimpleNamespace

import numpy as np
import pytest

from freefall import instant, voice_win as voice, win_app

N = 320


def tone(freq, rms):
    t = np.arange(N) / 16000
    return (np.sqrt(2) * rms * np.sin(2 * np.pi * freq * t)).astype("float32")


STRONG = tone(700, .04)
WEAK = tone(900, .00693)
QUIET = np.zeros(N, dtype="float32")
MARK = tone(1200, .00693)


def marked_frames(audio):
    blocks = audio.reshape(-1, N)
    return int((abs(np.fft.rfft(blocks)[:, 24]) > 0.3).sum())


class Stream:
    generation = 1

    def __init__(self, frames):
        self.frames = iter(frames + [QUIET] * 85)
        self.read = 0
        self.before_read = {}

    def get_noise_floor(self):
        return .002

    def get_pre_roll(self):
        return []

    def is_running(self):
        return True

    def read_chunk(self, timeout_s):
        self.read += 1
        if self.read in self.before_read:
            self.before_read[self.read]()
        return next(self.frames)


@pytest.fixture
def endpoint(monkeypatch, tmp_path):
    engine = voice.LocalVoiceEngine()
    engine._vad = voice.SileroVadAdapter(tmp_path / "absent.onnx")
    engine._recognizer = object()
    # A real worker with completion barriers. Avoid timing assumptions on
    # loaded CI hosts and do not substitute Future.done() or its result.
    jobs = []

    class ObservedPool(ThreadPoolExecutor):
        def submit(self, fn, audio):
            task = super().submit(fn, audio)
            jobs.append(task)
            return task

    monkeypatch.setattr(voice, "ThreadPoolExecutor", ObservedPool)

    def run(stream, decode, events, *, preview=True, **kwargs):
        engine.transcribe_samples = decode
        if preview:
            for index in (10, 19):
                stream.before_read[index] = lambda: jobs[-1].result(timeout=3)
            kwargs.update(fast_command_matcher=instant.is_complete_fast_command,
                          on_interim=lambda text, final, ms: events.append((text, final)))
        result = engine.listen_once(warm_stream=stream, **kwargs)
        assert engine.vad_backend == "energy_fallback"
        return result

    return run, jobs, engine


def result(text):
    return voice.VoiceResult(ok=True, text=text, engine="test")


@pytest.mark.parametrize("release_at", [26, 29, None], ids=["normal", "delayed", "after-final"])
def test_weak_tail_supersedes_queued_preview(endpoint, release_at):
    run, jobs, _ = endpoint
    mic = Stream([STRONG] * 18 + [WEAK] * 7 + [MARK] * 3)
    release = Event()
    started = Event()
    events, decoded = [], []

    def decode(audio):
        marked = marked_frames(audio)
        decoded.append((len(audio) // N, marked))
        if len(audio) == 25 * N:
            started.set()
            assert release.wait(5)
            return result("打开计算机")
        return result("打开计算器" if marked == 3 else "下滑")

    def finish_old():
        assert started.wait(3)
        release.set()
        assert jobs[2].result(timeout=3).text == "打开计算机"

    mic.before_read[26] = lambda: started.wait(3)
    if release_at:
        mic.before_read[release_at] = finish_old
        mic.before_read[31] = lambda: jobs[-1].result(timeout=3)
    try:
        actual = run(mic, decode, events)
        assert started.is_set()
        assert actual.ok and actual.text == "打开计算器"
        assert actual.metrics.early_stopped is bool(release_at)
        assert events[-1] == ("打开计算器", True)
        assert sum(final for _, final in events) == 1
        assert all(text != "打开计算机" for text, _ in events)
        assert (25, 0) in decoded and decoded[-1][1] == 3
        assert 440 <= actual.metrics.strong_tail_ms <= 620
        snapshot = events.copy()
    finally:
        release.set()
    assert jobs[2].result(timeout=3).text == "打开计算机"
    assert events == snapshot


@pytest.mark.parametrize("level", [.00693, .004])
def test_full_decode_includes_subthreshold_tail(endpoint, level):
    run, _, _ = endpoint
    mic = Stream([STRONG] * 18 + [QUIET] * 8 + [tone(1200, level)] * 7)
    seen = []

    def decode(audio):
        seen.append((len(audio) // N, marked_frames(audio)))
        return result("打开计算器")

    actual = run(mic, decode, [], preview=False)
    assert actual.ok and seen == [(18 + 8 + 7 + 8, 7)]


@pytest.mark.parametrize("last", [QUIET, tone(750, .004)])
def test_quiet_or_single_fade_keeps_custom_budget(endpoint, last):
    run, jobs, _ = endpoint
    mic = Stream([STRONG] * 18 + [last])
    mic.before_read[26] = lambda: jobs[-1].result(timeout=3)
    actual = run(mic, lambda audio: result("下滑"), [], early_stop_silence_s=.16, end_silence_s=.32)
    assert actual.ok and actual.metrics.early_stopped
    assert actual.metrics.tail_wait_ms == 160 and mic.read == 26


def test_sustained_noise_has_bounded_work_and_duration(endpoint):
    run, jobs, _ = endpoint
    mic = Stream([STRONG] * 18 + [WEAK] * 80)
    actual = run(mic, lambda audio: result("下滑"), [])
    assert actual.ok and actual.metrics.speech_ms == 560
    assert not actual.metrics.early_stopped and len(jobs) <= 3
    assert 620 <= actual.metrics.strong_tail_ms <= 820


def test_pending_verb_resumed_weakly_at_700ms(endpoint):
    run, jobs, _ = endpoint
    mic = Stream([STRONG] * 18 + [QUIET] * 35 + [MARK] * 10)
    seen = []

    def decode(audio):
        n = marked_frames(audio)
        seen.append(n)
        return result("点击设置" if n == 10 else "点击")

    actual = run(mic, decode, [])
    assert actual.ok and actual.text == "点击设置"
    assert seen[-1] == 10 and len(jobs) <= 4
    assert 900 <= actual.metrics.strong_tail_ms <= 1160


@pytest.mark.parametrize("change", ["mic", "utterance"])
def test_replaced_recording_cannot_finalize(endpoint, change):
    run, jobs, engine = endpoint
    mic = Stream([STRONG] * 18)
    events = []

    def replace():
        jobs[-1].result(timeout=3)
        if change == "mic":
            mic.generation += 1
        else:
            engine._utterance_seq += 1

    mic.before_read[26] = replace
    actual = run(mic, lambda audio: result("打开计算机"), events)
    assert not actual.ok and ("已切换" in actual.error or "已被替换" in actual.error)
    assert not any(final for _, final in events)


def test_interim_from_older_recording_cannot_overwrite_current_ui():
    app = win_app.FreefallWindowsApp.__new__(win_app.FreefallWindowsApp)
    app._voice_generation = 12
    app._voice_listening = True
    app._voice_monitor = None
    app.guide_overlay = SimpleNamespace(visible=False)
    app.ui_queue = queue.Queue()
    shown = []
    app._set_interim_preview = lambda text, final: shown.append((text, final))
    app.ui_queue.put(("interim", ("打开计算器", True, 31), 12))
    app.ui_queue.put(("interim", ("打开计算机", False, 22), 11))
    app._poll_queue_once()
    assert shown == [("打开计算器", True)]
    app._voice_listening = False
    app.ui_queue.put(("interim", ("打开计算机", True, 32), 12))
    app._poll_queue_once()
    assert shown == [("打开计算器", True)]


def test_delayed_preview_in_same_generation_after_final_is_ignored():
    app = win_app.FreefallWindowsApp.__new__(win_app.FreefallWindowsApp)
    app._voice_generation = 9
    app._voice_listening = True
    app._voice_monitor = None
    app.guide_overlay = SimpleNamespace(visible=False)
    app.ui_queue = queue.Queue()
    shown = []
    app._set_interim_preview = lambda text, final: shown.append((text, final))
    app.ui_queue.put(("interim", ("打开计算器", True, 31), 9))
    app.ui_queue.put(("interim", ("打开计算机", False, 33), 9))
    app._poll_queue_once()
    app.ui_queue.put(("interim", ("打开计算机", False, 35), 9))
    app._poll_queue_once()
    assert shown == [("打开计算器", True)]
    app._voice_generation += 1
    app.ui_queue.put(("interim", ("下滑", False, 10), 10))
    app._poll_queue_once()
    assert shown[-1] == ("下滑", False)
