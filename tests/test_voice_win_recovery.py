"""Deterministic PortAudio snapshots, no hardware or model access."""
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from freefall import voice_win as voice


def eventually(predicate, limit=4):
    deadline = time.monotonic() + limit
    while not predicate():
        assert time.monotonic() < deadline, "microphone worker stalled"
        time.sleep(0.005)


def endpoint(name, rate=16000, channels=1):
    return dict(name=name, default_samplerate=rate, max_input_channels=channels, hostapi=0)


class PortAudioError(Exception):
    pass


class Audio:
    def __init__(self):
        self.devices = [endpoint("A"), endpoint("B")]
        self.default = SimpleNamespace(device=[0, -1])
        self.opened = []
        self.owners = set()
        self.peak = 0
        self.fail = False
        self.gate = None
        self.now = 0.0
        self.probes = 0

    def query_hostapis(self):
        return [dict(name="Windows WASAPI")]

    def query_devices(self, device=None, kind=None):
        if device is not None:
            return self.devices[device]
        self.probes += 1
        return self.devices

    def InputStream(self, device, callback, **kwargs):
        self.owners.add(threading.current_thread())
        if self.fail:
            raise PortAudioError("busy")
        stream = SimpleNamespace(device=device if device is not None else self.default.device[0],
                                 callback=callback, active=False, closed=False, **kwargs)
        self.opened.append(stream)

        def start():
            if self.gate:
                assert self.gate.wait(4)
            stream.active = True
            self.peak = max(self.peak, sum(s.active for s in self.opened))

        def stop():
            self.owners.add(threading.current_thread())
            stream.active = False

        def close():
            self.owners.add(threading.current_thread())
            stream.closed = True

        stream.start, stream.stop, stream.close = start, stop, close
        return stream

    def tick(self):
        before = self.probes
        self.now += 0.26
        eventually(lambda: self.probes > before)

    def send(self, value=0, status=None):
        s = self.opened[-1]
        block = np.full((s.blocksize, s.channels), value, np.float32)
        s.callback(block, len(block), None, status)


@pytest.fixture
def audio(monkeypatch):
    sd = Audio()
    monkeypatch.setitem(sys.modules, "sounddevice", sd)
    sd.mic = voice.WarmMicStream()
    sd.mic._clock = lambda: sd.now
    sd.engine = voice.LocalVoiceEngine(config=SimpleNamespace(mic_device=None, stt_engine="local_fast"))
    sd.engine.warm_stream = sd.mic
    yield sd
    if sd.gate:
        sd.gate.set()
    sd.mic.stop()
    assert sd.mic._worker is None
    assert all(s.closed for s in sd.opened)
    assert sd.peak <= 1
    assert len(sd.owners) <= 1


def test_zero_heartbeat(audio):
    audio.mic.start()
    for _ in range(8):
        audio.send()
        audio.tick()
    assert len(audio.opened) == 1
    assert audio.mic.latest_rms() == 0


@pytest.mark.parametrize("explicit", [False, True])
def test_default_change(audio, explicit):
    mic = audio.mic
    mic.device = 0 if explicit else None
    mic.start()
    audio.default.device[0] = 1
    audio.tick()
    audio.tick()
    if explicit:
        audio.tick()
        assert mic.active_device == 0 and len(audio.opened) == 1
    else:
        eventually(lambda: mic.active_device == 1)
        assert audio.engine.get_audio_telemetry()["preferred_device_id"] is None


def test_unplug_and_return_at_different_index(audio):
    mic = audio.mic
    mic.device = "0"
    mic.start()
    telemetry = audio.engine.get_audio_telemetry
    key = telemetry()["preferred_device_id"]
    assert key == telemetry()["actual_device_id"] and key.startswith("mic-")
    audio.devices = [endpoint("B")]
    audio.tick()
    audio.tick()
    eventually(lambda: telemetry()["fallback_active"])
    assert telemetry()["preferred_device_id"] == key != telemetry()["actual_device_id"]
    audio.devices.append(endpoint("A"))
    audio.tick()
    assert mic.device_name == "B"
    audio.tick()
    eventually(lambda: mic.active_device == 1)
    assert telemetry()["actual_device_id"] == key
    assert not telemetry()["fallback_active"]


@pytest.mark.parametrize("rate", [8000, 48000, 192000])
def test_hfp_format(audio, rate):
    mic = audio.mic
    mic.start()
    audio.devices[0] = endpoint("A", rate, 2)
    audio.tick()
    audio.tick()
    if rate == 192000:
        eventually(lambda: mic.error == "unsupported_format")
        assert not mic.is_running() and mic.read_chunk(0) is None
        return
    eventually(lambda: len(audio.opened) == 2 and mic.is_running())
    s = audio.opened[-1]
    assert (s.channels, s.samplerate) == (2, rate)
    audio.send([1, 0.75])
    np.testing.assert_allclose(mic.read_chunk(0), np.full(320, 0.875))


@pytest.mark.parametrize("status", [True, False])
def test_callback_fault(audio, status):
    mic = audio.mic
    mic.start()

    class Broken:
        @property
        def shape(self):
            raise PortAudioError("lost")

    old = audio.opened[0]
    for _ in range(10):
        old.callback(Broken(), 320, None, status)
    eventually(lambda: mic._state == "recovering")
    eventually(lambda: len(audio.opened) == 2 and mic.is_running())
    assert old.closed and mic._reason == ("callback_status" if status else "callback_error")


def test_watchdog(audio):
    mic = audio.mic
    mic.start()
    audio.now = 1
    eventually(lambda: audio.probes >= 2)
    assert mic.is_running()
    audio.now += 0.01
    eventually(lambda: len(audio.opened) == 2 and mic.is_running())
    assert mic._reason == "heartbeat_timeout"


def test_no_mic_backoff_and_interrupt(audio):
    mic = audio.mic
    audio.devices = []
    waits = []
    wait = mic._wake.wait

    def advance(delay):
        waits.append(delay)
        audio.now += delay
        return wait(delay) if len(waits) >= 5 else False

    mic._wake.wait = advance
    mic.start()
    eventually(lambda: len(waits) >= 5)
    assert waits == [0.25, 0.5, 1, 2, 2]
    assert audio.probes == 5
    started = time.monotonic()
    mic.stop()
    assert time.monotonic() - started < 1


@pytest.mark.parametrize("selector", ["0", "不存在的麦"])
def test_unresolved_preference(audio, selector):
    audio.devices = []
    audio.fail = True
    audio.mic.device = selector
    audio.mic.start()
    telemetry = audio.engine.get_audio_telemetry()
    assert audio.mic.error == "no_input"
    assert telemetry["preferred_device_id"] == f"unresolved:{selector}"
    assert telemetry["actual_device_id"] is None


def test_both_busy_backoff(audio):
    mic = audio.mic
    mic.device = "A"
    audio.default.device[0] = 1
    audio.fail = True
    waits = []
    wait = mic._wake.wait

    def advance(delay):
        waits.append((delay, mic._attempts))
        return wait(delay) if len(waits) >= 5 else False

    mic._wake.wait = advance
    mic.start()
    eventually(lambda: len(waits) >= 5)
    assert waits == [(0.25, 1), (0.5, 2), (1, 3), (2, 4), (2, 5)]
    assert audio.probes == 10


def test_stop_rejects_inflight_callback(audio):
    mic = audio.mic
    mic.start()
    entered, resume = threading.Event(), threading.Event()
    block = np.ones((320, 1), np.float32)

    class Paused:
        shape = block.shape

        def __getitem__(self, key):
            entered.set()
            assert resume.wait(4)
            return block[key]

    producer = threading.Thread(target=audio.opened[0].callback, args=(Paused(), 320, None, None))
    producer.start()
    assert entered.wait(2)
    mic.stop()
    resume.set()
    producer.join(2)
    assert not producer.is_alive()
    mic._callback(block, 320, None, None)
    with mic._pre.lock:
        mic._callback(block, 320, None, None, locked=True)
    assert mic._written == mic._pre.total_samples == 0
    assert not mic.get_pre_roll() and mic._data_event.empty()


def test_stop_during_switch(audio):
    mic = audio.mic
    mic.start()
    old = audio.opened[0]
    audio.send(0.5)
    audio.gate = threading.Event()
    switch = threading.Thread(target=audio.engine.switch_input_device, args=(1,))
    switch.start()
    eventually(lambda: len(audio.opened) == 2)
    stop = threading.Thread(target=mic.stop)
    stop.start()
    eventually(lambda: mic._stopped)
    mic.request_recovery("lost", mic.generation)
    old.callback(np.ones((320, 1)), 320, None, None)
    audio.gate.set()
    for t in (switch, stop):
        t.join(2)
        assert not t.is_alive()
    assert not mic.is_running() and mic.read_chunk(0) is None
    assert not mic.get_pre_roll() and all(s.closed for s in audio.opened)


def test_flapping(audio):
    mic = audio.mic
    mic.start()
    for device in (1, 0, 1):
        audio.default.device[0] = device
        audio.tick()
    eventually(lambda: len(audio.opened) == 2 and mic.is_running())
    assert mic._reason == "device_changed"
    assert mic.active_device == 1 and audio.opened[0].closed


def test_repeated_errors_preserve_pending_reason(audio):
    mic = audio.mic
    mic.request_recovery("format_changed", mic.generation)
    for _ in range(64):
        mic.request_recovery("callback_error", mic.generation)
    assert list(mic._requests) == [(mic.generation, "format_changed"),
                                   (mic.generation, "callback_error")]


def test_retry_resets_and_discards_history(audio):
    mic = audio.mic
    mic.start()
    audio.send(0.5)
    assert mic.get_pre_roll()
    old = audio.opened[0]
    audio.fail = True
    mic.request_recovery("lost", mic.generation)
    eventually(lambda: mic._attempts == 1)
    audio.fail = False
    eventually(mic.is_running)
    old.callback(np.ones((320, 1)), 320, None, None)
    assert mic._attempts == 0 and mic.read_chunk(0) is None
    assert not mic.get_pre_roll()
    assert mic._pre.total_samples == mic._pre.consumed_until


def test_mid_utterance_change_never_decodes(audio, monkeypatch):
    mic, engine = audio.mic, audio.engine
    mic.start()
    engine._recognizer = object()
    engine._config.asr_language = "zh"
    engine.transcribe_samples = Mock()
    monkeypatch.setattr(voice, "SileroVadAdapter", lambda: SimpleNamespace(
        frames=lambda x: [x], classify=lambda *_: True, vad_backend="silero"))
    audio.send(0.5)
    result = engine.listen_once(warm_stream=mic, on_speech_start=lambda: engine.switch_input_device(1))
    assert not result.ok and "切换" in result.error
    engine.transcribe_samples.assert_not_called()


def test_callback_does_not_wait_for_consumer_or_lifecycle(audio):
    mic = audio.mic
    mic.start()
    with mic._pre.lock, mic._lifecycle:
        before = mic._pre._data.tobytes()
        producer = threading.Thread(target=audio.send, args=(0.5,))
        producer.start()
        producer.join(1)
        assert not producer.is_alive()
        assert mic._written == mic._pre.total_samples == 0
        assert mic._pre._data.tobytes() == before
    assert mic.read_chunk(0) is None


def test_driver_inactive_recovers_before_timeout(audio):
    mic = audio.mic
    mic.start()
    audio.opened[0].active = False
    eventually(lambda: len(audio.opened) == 2 and mic.is_running())
    assert mic._reason == "inactive"
    assert audio.now == 0


def test_long_block_extends_watchdog(audio):
    mic = audio.mic = audio.engine.warm_stream = voice.WarmMicStream(chunk_ms=400)
    mic._clock = lambda: audio.now
    mic.start()
    audio.now = 1.8
    eventually(lambda: audio.probes >= 2)
    assert mic.is_running()
    audio.now = 2.01
    eventually(lambda: len(audio.opened) == 2 and mic.is_running())


def test_preferred_busy_then_available(audio, monkeypatch):
    mic = audio.mic
    mic.device = "A"
    audio.default.device[0] = 1
    original = audio.InputStream

    def busy(device, **kwargs):
        if device == 0:
            raise PortAudioError("busy")
        return original(device=device, **kwargs)

    monkeypatch.setattr(audio, "InputStream", busy)
    mic.start()
    assert mic.active_device == 1 and mic._plan.is_fallback
    monkeypatch.setattr(audio, "InputStream", original)
    for _ in range(9):
        audio.send()
        audio.tick()
    eventually(lambda: mic.active_device == 0)
    assert not mic._plan.is_fallback and mic.device == "A"


@pytest.mark.parametrize("operation", ["InputStream", "stop", "close"])
def test_blocked_driver_does_not_hold_caller(audio, monkeypatch, operation):
    mic = audio.mic
    entered, release = threading.Event(), threading.Event()
    if operation != "InputStream":
        mic.start()
    target = audio if operation == "InputStream" else audio.opened[0]
    original = getattr(target, operation)

    def blocked(*args, **kwargs):
        entered.set()
        release.wait(3)
        return original(*args, **kwargs)

    monkeypatch.setattr(target, operation, blocked)
    try:
        if operation == "InputStream":
            started = time.monotonic()
            mic.start()
            assert time.monotonic() - started < 0.5
        started = time.monotonic()
        mic.stop()
        assert time.monotonic() - started < 0.2
        assert entered.is_set() and not mic.is_running()
    finally:
        release.set()
        eventually(lambda: mic._worker is None)


def test_hfp_discards_partial_frame(audio):
    mic = audio.mic
    mic.start()
    old = audio.opened[0]
    half = np.full((160, 1), -1, np.float32)
    old.callback(half, 160, None, None)
    assert mic.get_pre_roll()
    audio.devices[0] = endpoint("A", 8000, 2)
    audio.tick()
    audio.tick()
    eventually(lambda: len(audio.opened) == 2 and mic.is_running())
    old.callback(half, 160, None, None)
    assert not mic.get_pre_roll() and mic.read_chunk(0) is None
    audio.send([1, 1])
    np.testing.assert_array_equal(mic.read_chunk(0), np.ones(320, np.float32))


def test_stop_interrupts_two_second_backoff(audio):
    mic = audio.mic
    audio.devices = []
    sleeping = threading.Event()
    wait = mic._wake.wait

    def skip_short_delays(delay):
        if delay < 2:
            return False
        sleeping.set()
        return wait(delay)

    mic._wake.wait = skip_short_delays
    mic.start()
    assert sleeping.wait(1) and mic._reason == "no_input"
    started = time.monotonic()
    mic.stop()
    assert time.monotonic() - started < 0.2
    assert mic._worker is None
