"""Offline Windows audio and OCR regression tests. No device or model required."""
import asyncio
import hashlib
import io
import logging
import os
import sys
import threading
import tomllib
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import numpy as np
import pytest
from PIL import Image

from freefall import instant, model_downloader as dl, voice_win as voice
from freefall.config import Config, load_config, save_user_config


@pytest.fixture
def model_dir():
    with TemporaryDirectory(prefix="freefall-voice-") as root:
        yield Path(root)


@pytest.mark.parametrize("peak, expected", [
    (0.001, 0.001), (0.005, 0.005), (0.006, 0.072), (0.05, 0.6),
    (0.1, 0.85), (0.749, 0.85), (0.75, 0.75), (0.9, 0.9), (1.5, 1.0),
])
def test_normalize_gain_and_boundaries(peak, expected):
    x = np.array([-peak, 0, peak])
    result = voice.normalize_utterance(x)
    assert result.dtype == np.float32
    np.testing.assert_allclose(result, [-expected, 0, expected], rtol=1e-6)
    np.testing.assert_array_equal(x, [-peak, 0, peak])


def test_normalize_nonfinite_before_dc_removal():
    x = np.array([np.nan, np.inf, -np.inf, -0.1, 0.1])
    result = voice.normalize_utterance(x)
    assert np.isfinite(result).all()
    np.testing.assert_allclose(result, [0, 0, 0, -0.85, 0.85])


def test_empty_and_dc_removal_before_gain():
    empty = voice.normalize_utterance(np.array([]))
    assert empty.size == 0 and empty.dtype == np.float32
    x = np.array([0.875, 1, 1.125], dtype=np.float32)
    np.testing.assert_allclose(voice.normalize_utterance(x), [-0.85, 0, 0.85])
    np.testing.assert_array_equal(x, [0.875, 1, 1.125])


def test_config_round_trip_and_missing_fields(model_dir, monkeypatch):
    for name in ("ASR_LANGUAGE", "MIC_DEVICE"):
        monkeypatch.delenv("FREEFALL_" + name, raising=False)
    path = model_dir / "old.toml"
    path.write_text('mode = "guide"', encoding="utf-8")
    cfg = load_config(path)
    assert cfg.asr_language == "zh" and cfg.mic_device is None
    for device, language in [(3, "auto"), ("USB 话筒", "en"), (None, "bad")]:
        save_user_config(dict(mic_device=device, asr_language=language), path)
        cfg = load_config(path)
        assert cfg.mode == "guide" and cfg.mic_device == device
        assert cfg.asr_language == ("zh" if language == "bad" else language)
    path.write_text("asr_language = 3", encoding="utf-8")
    assert load_config(path).asr_language == "zh"


@pytest.mark.parametrize("raw, expected", [
    ("", None), ("DEFAULT", None), ("None", None), ("Auto", None), ("-1", None),
    ("0", 0), ("021", 21), ("USB 3", "USB 3"), ("+1", "+1"), (" 3 ", " 3 "),
])
def test_mic_env_override(model_dir, monkeypatch, caplog, raw, expected):
    path = model_dir / "mic.toml"
    path.write_text("mic-device = 7", encoding="utf-8")
    monkeypatch.setenv("FREEFALL_MIC_DEVICE", raw)
    with caplog.at_level(logging.WARNING):
        assert load_config(path).mic_device == expected
    if raw == "-1":
        assert any(r.levelno == logging.WARNING and "FREEFALL_MIC_DEVICE" in r.message
                   for r in caplog.records)


@pytest.mark.parametrize("device", [None, 3])
def test_save_removes_both_toml_aliases(model_dir, device):
    path = model_dir / "aliases.toml"
    path.write_text('mic_device = 8\nmic-device = 7\nasr_language = "en"\nasr-language = "zh"\n',
                    encoding="utf-8")
    save_user_config({"mic-device": device, "asr_language": "auto"}, path)
    expected = {"asr_language": "auto"}
    if device is not None:
        expected["mic_device"] = device
    assert tomllib.loads(path.read_text(encoding="utf-8")) == expected


@pytest.mark.parametrize("options, expected", [
    ({}, "zh"), ({"asr_language": "auto"}, "auto"), ({"asr_language": "en"}, "en"),
    ({"asr_language": "invalid"}, "zh"),
])
def test_sensevoice_language(model_dir, monkeypatch, options, expected):
    for name in ("model.int8.onnx", "tokens.txt"):
        (model_dir / name).touch()
    sherpa = Mock()
    monkeypatch.setitem(sys.modules, "sherpa_onnx", sherpa)
    engine = voice.LocalVoiceEngine(model_dir, config=Config(**options))
    assert engine.warm_up()
    assert sherpa.OfflineRecognizer.from_sense_voice.call_args.kwargs["language"] == expected


def test_resolve_silero_vad_path(model_dir, monkeypatch):
    monkeypatch.setenv("FREEFALL_MODEL_DIR", str(model_dir))
    monkeypatch.setattr(dl.urllib.request, "build_opener", lambda *a: pytest.fail("network"))
    app = model_dir / "app"
    bundle = model_dir / "bundle"
    monkeypatch.setattr(sys, "executable", str(app / "FreefallWindows.exe"))
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
    user = model_dir / dl.SILERO_VAD_FILENAME
    bundled, internal, flat = [
        root / "models" / dl.SILERO_VAD_FILENAME for root in (bundle, app / "_internal", app)
    ]
    for path in (bundled, internal, flat):
        path.parent.mkdir(parents=True)
        path.touch()
    assert dl.resolve_silero_vad_path() == user
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    user.touch()
    assert dl.resolve_silero_vad_path() == user
    user.unlink()
    assert dl.resolve_silero_vad_path() == bundled
    sherpa = Mock()
    monkeypatch.setitem(sys.modules, "sherpa_onnx", sherpa)
    assert voice.SileroVadAdapter().vad_backend == "silero"
    assert sherpa.SileroVadModelConfig.call_args.kwargs["model"] == str(bundled)
    monkeypatch.delattr(sys, "_MEIPASS")
    assert dl.resolve_silero_vad_path() == internal.resolve()
    internal.unlink()
    assert dl.resolve_silero_vad_path() == flat.resolve()
    flat.unlink()
    assert dl.resolve_silero_vad_path() == user


def test_ensure_silero_vad_model(model_dir, monkeypatch):
    monkeypatch.delenv("FREEFALL_NO_MODEL_DOWNLOAD", raising=False)
    monkeypatch.setenv("FREEFALL_MODEL_DIR", str(model_dir))
    data = b"x" * dl.SILERO_VAD_SIZE
    monkeypatch.setattr(dl, "SILERO_VAD_SHA256", hashlib.sha256(data).hexdigest())
    opener = Mock()
    opener.open.return_value = io.BytesIO(data)
    path = dl.ensure_silero_vad_model(opener=opener)
    assert path == model_dir / "silero_vad.onnx"
    assert dl.compute_file_sha256(path) == dl.SILERO_VAD_SHA256
    assert dl.ensure_silero_vad_model(target_dir=model_dir, opener=opener) == path
    opener.open.assert_called_once_with(dl.SILERO_VAD_URL, timeout=30)
    assert list(model_dir.iterdir()) == [path]


@pytest.mark.parametrize("existing", [False, True])
def test_silero_vad_hash_failure_preserves_target(model_dir, monkeypatch, existing):
    monkeypatch.delenv("FREEFALL_NO_MODEL_DOWNLOAD", raising=False)
    path = model_dir / dl.SILERO_VAD_FILENAME
    if existing:
        path.write_bytes(b"custom model")
    opener = Mock()
    opener.open.return_value = io.BytesIO(b"x" * dl.SILERO_VAD_SIZE)
    with pytest.raises(ValueError, match="SHA256"):
        dl.ensure_silero_vad_model(target_dir=model_dir, opener=opener)
    assert list(model_dir.iterdir()) == ([path] if existing else [])
    if existing:
        assert path.read_bytes() == b"custom model"


@pytest.mark.parametrize("url", ["http://github.com/file", "https://github.com.example.org/file"])
def test_silero_vad_rejects_unsafe_redirect(monkeypatch, url):
    monkeypatch.setenv("FREEFALL_ALLOW_CLEARTEXT_MODEL_URL", "1")
    with pytest.raises(ValueError, match="Unsafe"):
        dl._SileroRedirect().redirect_request(None, None, 302, "", {}, url)


@pytest.mark.parametrize("failure", ["missing", "corrupt", "api", "call"])
def test_silero_fallback(model_dir, monkeypatch, caplog, failure):
    path = model_dir / "silero_vad.onnx"
    if failure != "missing":
        path.write_bytes(b"corrupt")
    sherpa = Mock()
    detector = sherpa.VoiceActivityDetector.return_value
    if failure == "corrupt":
        sherpa.VoiceActivityDetector.side_effect = ValueError("invalid graph")
    elif failure == "api":
        detector.is_speech_detected = None
    elif failure == "call":
        detector.accept_waveform.side_effect = RuntimeError("failed inference")
    monkeypatch.setitem(sys.modules, "sherpa_onnx", sherpa)
    with caplog.at_level(logging.WARNING):
        vad = voice.SileroVadAdapter(path)
        assert vad.classify(np.zeros(512, dtype=np.float32)) is (False if failure == "call" else None)
    assert vad.vad_backend == "energy_fallback"
    assert any(r.levelno == logging.WARNING and "Silero" in r.message for r in caplog.records)
    if failure in {"api", "call"}:
        detector.close.assert_called_once()


def test_silero_reset_and_first_failed_frame(model_dir, monkeypatch):
    path = model_dir / "silero_vad.onnx"
    path.touch()
    sherpa = Mock()
    monkeypatch.setitem(sys.modules, "sherpa_onnx", sherpa)
    detector = sherpa.VoiceActivityDetector.return_value
    detector.accept_waveform.side_effect = RuntimeError("inference")
    vad = voice.SileroVadAdapter(path)
    assert not list(vad.frames(np.ones(317, dtype=np.float32)))
    vad.reset()
    detector.reset.assert_called_once()
    assert vad._used == 0 and not vad._partial.any()
    raw = (0.1 * np.sin(np.arange(960) * 2 * np.pi * 700 / 16000)).astype("float32")
    frame, = vad.frames(raw[:640])
    assert vad.classify(frame) is True
    assert vad.vad_backend == "energy_fallback"
    np.testing.assert_array_equal(frame, raw[:512])
    np.testing.assert_array_equal(np.concatenate([frame, *vad.frames(raw[640:])]), raw)


def test_failed_silero_onset_reaches_transcription(model_dir, monkeypatch):
    monkeypatch.setattr(voice, "models_root_dir", lambda: model_dir)
    (model_dir / "silero_vad.onnx").touch()
    sherpa = Mock()
    monkeypatch.setitem(sys.modules, "sherpa_onnx", sherpa)
    detector = sherpa.VoiceActivityDetector.return_value
    detector.accept_waveform.side_effect = RuntimeError("inference")
    speech = (0.05 * np.sin(np.arange(320 * 18) * 2 * np.pi * 700 / 16000)).astype("float32")
    raw = np.pad(speech, (0, 320 * 22))
    chunks = iter(raw.reshape(-1, 320))
    mic = SimpleNamespace(is_running=lambda: True, get_pre_roll=list, get_noise_floor=lambda: 0.002,
                          read_chunk=lambda timeout_s: next(chunks))
    engine = voice.LocalVoiceEngine(model_dir)
    engine._recognizer = object()
    engine.transcribe_samples = Mock(return_value=voice.VoiceResult(True, "完成"))
    assert engine.listen_once(warm_stream=mic).ok
    assert engine.vad_backend == "energy_fallback"
    np.testing.assert_array_equal(detector.accept_waveform.call_args.args[0], speech[:512])
    expected = voice.normalize_utterance(np.pad(speech, (0, 1280)))
    np.testing.assert_array_equal(engine.transcribe_samples.call_args.args[0], expected)


def test_silero_trim_longer_than_audio():
    audio = np.ones(100, dtype=np.float32)
    assert voice._trim_silero_tail(audio, 87).size == 0  # trim 112, never audio[:-12]
    assert voice._trim_silero_tail(audio, 81).size == 84


def test_silero_residuals_and_raw_frames(model_dir, monkeypatch):
    path = model_dir / "silero_vad.onnx"
    path.touch()
    sherpa = Mock()
    monkeypatch.setitem(sys.modules, "sherpa_onnx", sherpa)
    vad = voice.SileroVadAdapter(path)
    assert vad.vad_backend == "silero"
    assert sherpa.SileroVadModelConfig.call_args.kwargs["window_size"] == 512
    detector = sherpa.VoiceActivityDetector.return_value
    detector.is_speech_detected.side_effect = [True, False, True, False, True]
    raw = np.arange(2560, dtype=np.float32) / 10000
    chunks = np.split(raw, [320, 640, 715, 960, 1701, 2240])
    decisions = [vad.classify(f) for chunk in chunks for f in vad.frames(chunk)]
    assert decisions == [True, False, True, False, True]
    frames = [call.args[0] for call in detector.accept_waveform.call_args_list]
    assert all(f.shape == (512,) for f in frames)
    np.testing.assert_array_equal(np.concatenate(frames), raw)


def test_quiet_silero_speech_keeps_raw_preroll(model_dir, monkeypatch):
    monkeypatch.setattr(voice, "models_root_dir", lambda: model_dir)
    (model_dir / "silero_vad.onnx").touch()
    sherpa = Mock()
    monkeypatch.setitem(sys.modules, "sherpa_onnx", sherpa)
    detector = sherpa.VoiceActivityDetector.return_value
    detector.is_speech_detected.side_effect = [False] * 12 + [True] * 10 + [False] * 14
    # Quiet enough to fail spectral onset, loud enough for final gain.
    speech = np.tile(np.array([-0.006, 0.006], dtype=np.float32), 2560)
    prefix = np.linspace(-0.001, 0.001, 12 * 512, dtype=np.float32)
    raw = np.concatenate([prefix, speech, np.zeros(15 * 512, dtype=np.float32)])
    chunks = iter(raw[i:i + 320] for i in range(0, raw.size, 320))
    mic = SimpleNamespace(is_running=lambda: True, get_pre_roll=list, get_noise_floor=lambda: 0.002,
                          read_chunk=lambda timeout_s: next(chunks))
    engine = voice.LocalVoiceEngine(model_dir)
    engine._recognizer = object()
    engine.transcribe_samples = Mock(return_value=voice.VoiceResult(True, "设置"))
    result = engine.listen_once(warm_stream=mic)
    assert result.ok and result.metrics.speech_ms == 320 and result.metrics.tail_wait_ms == 448
    assert engine.vad_backend == "silero"
    expected = np.concatenate([prefix[-4608:], speech, np.zeros(1280, dtype=np.float32)])
    np.testing.assert_array_equal(engine.transcribe_samples.call_args.args[0],
                                  voice.normalize_utterance(expected))
    np.testing.assert_array_equal(np.concatenate([c.args[0] for c in detector.accept_waveform.call_args_list]),
                                  raw[:36 * 512])


def test_wrapped_preroll_and_immediate_rearm(model_dir, monkeypatch):
    monkeypatch.setattr(voice, "models_root_dir", lambda: model_dir)
    engine = voice.LocalVoiceEngine(model_dir)
    engine._recognizer = object()
    mic = voice.WarmMicStream()
    mic.is_running = lambda: True
    engine.transcribe_samples = Mock(return_value=voice.VoiceResult(True, "完成"))
    original = voice.normalize_utterance
    normalize = Mock(wraps=original)
    monkeypatch.setattr(voice, "normalize_utterance", normalize)
    speech = (0.03 * np.sin(np.arange(320) * 2 * np.pi * 700 / 16000)).astype("float32")
    quiet = np.zeros(320, dtype=np.float32)
    read = mic.read_chunk
    for count in (3, 24, 2):
        prefix = np.linspace(-0.002, 0.002, count * 320, dtype=np.float32)
        for block in prefix.reshape(-1, 320):
            mic._callback(block[:, None], 320, None, None)
        np.testing.assert_array_equal(np.concatenate(mic.get_pre_roll()), prefix[-4608:])
        source = iter([speech] * 18 + [quiet] * 24)

        def consume(timeout_s):
            mic._callback(next(source)[:, None], 320, None, None)
            return read(timeout_s)

        mic.read_chunk = consume
        assert engine.listen_once(warm_stream=mic).ok
        expected = np.concatenate([prefix[-4608:], np.tile(speech, 18), np.tile(quiet, 4)])
        np.testing.assert_array_equal(normalize.call_args.args[0], expected)
        np.testing.assert_array_equal(engine.transcribe_samples.call_args.args[0], original(expected))
        assert not mic.get_pre_roll()
        assert mic._pre.consumed_until == mic._pre.total_samples
    assert normalize.call_count == 3


def test_preroll_watermark_with_short_gap_and_wrap():
    ring = voice._PreRoll()
    ring.append(np.ones(5000, dtype=np.float32))
    ring.consume()
    gap = np.arange(319, dtype=np.float32)
    ring.append(gap)
    assert (ring.total_samples, ring.consumed_until) == (5319, 5000)
    np.testing.assert_array_equal(ring.snapshot(), gap)
    ring.clear()
    assert ring.total_samples == ring.consumed_until == 5319


def test_telemetry_does_not_wait_for_callback_lock():
    engine = voice.LocalVoiceEngine()
    mic = engine.warm_stream = voice.WarmMicStream()
    mic._callback(np.full((320, 1), 0.125, dtype=np.float32), 320, None, None)
    result = {}

    def read():
        result.update(engine.get_audio_telemetry())
        result["floor"] = mic.get_noise_floor()

    worker = threading.Thread(target=read)
    with mic._pre.lock:
        worker.start()
        worker.join(timeout=1)
        assert not worker.is_alive()
    assert result["floor"] == result["noise_floor"] == 0.002
    assert result["rms"] == 0.125


def test_consumer_owns_chunk_across_slot_wrap():
    mic = voice.WarmMicStream()
    block = np.full((320, 1), 0.004, dtype=np.float32)
    mic._callback(block, 320, None, None)
    chunk = mic.read_chunk(0)
    assert mic.get_noise_floor() > 0.002
    assert not np.shares_memory(chunk, mic._slots)
    zeros = np.zeros((len(mic._slots) * 320, 1), dtype=np.float32)
    mic._callback(zeros, len(zeros), None, None)
    np.testing.assert_array_equal(chunk, block[:, 0])


def test_switch_releases_before_open_and_recovers_default(monkeypatch):
    events = []
    devices = [dict(name="Default", default_samplerate=48000, max_input_channels=2, hostapi=0),
               dict(name="Speaker", max_input_channels=0)]

    class Stream:
        active = False

        def __init__(self, device, **kwargs):
            self.device = 0 if device is None else device
            events.append(("open", device))

        def start(self):
            if self.device == 9:
                raise OSError("unavailable")
            self.active = True

        def stop(self):
            self.active = False
            events.append(("stop", self.device))

        def close(self):
            events.append(("close", self.device))

    sd = SimpleNamespace(InputStream=Stream, default=SimpleNamespace(device=(0, 1)),
                         query_devices=lambda *a: devices[0] if a else devices,
                         query_hostapis=lambda: [{"name": "WASAPI"}])
    monkeypatch.setitem(sys.modules, "sounddevice", sd)
    engine = voice.LocalVoiceEngine(config=Config(mic_device=2))
    assert voice.list_input_devices() == [dict(id=0, name="Default", sample_rate=48000,
                                             channels=2, is_default=True, hostapi="WASAPI")]
    mic = engine.ensure_warm_mic()
    try:
        assert not engine.switch_input_device(9)
        assert engine.config.mic_device == 2
        assert mic.device is None and mic.is_running()
        mic._callback(np.full((320, 1), 0.125, dtype=np.float32), 320, None, None)
        telemetry = engine.get_audio_telemetry()
        assert telemetry["active_device"] == 0 and "unavailable" in telemetry["last_switch_error"]
        assert telemetry["rms"] == 0.125 and not telemetry["vad_active"]
        assert telemetry["device_name"] == "Default"
        assert engine.switch_input_device(3)
        assert engine.config.mic_device == 3
        assert engine.get_audio_telemetry()["last_switch_error"] is None
        assert engine.get_audio_telemetry()["active_device"] == 3
    finally:
        engine.stop_warm_mic()
    assert events == [(op, dev if op == "open" else dev or 0)
                      for dev in (2, 9, None, 3) for op in ("open", "stop", "close")]


def test_switch_both_devices_fail(monkeypatch):
    stream = Mock(side_effect=OSError("no devices"))
    monkeypatch.setitem(sys.modules, "sounddevice", SimpleNamespace(InputStream=stream))
    engine = voice.LocalVoiceEngine(config=Config(mic_device="previous"))
    assert not engine.switch_input_device(9)
    assert [call.kwargs["device"] for call in stream.call_args_list] == [9, None]
    assert engine.config.mic_device == "previous"
    assert not engine.warm_stream.is_running()
    telemetry = engine.get_audio_telemetry()
    assert telemetry["last_switch_error"] and telemetry["active_device"] is None


def test_cold_mic_fallback_keeps_recording(model_dir, monkeypatch):
    monkeypatch.setattr(voice, "models_root_dir", lambda: model_dir)
    speech = (0.08 * np.sin(np.arange(320) * 2 * np.pi * 700 / 16000)).astype("float32")
    quiet = np.zeros_like(speech)
    bad, good = Mock(), Mock(active=True)
    bad.start.side_effect = OSError("disconnected")

    def open_stream(device, callback, **kwargs):
        if device is not None:
            return bad
        good.start.side_effect = lambda: [callback(f[:, None], 320, None, None)
                                          for f in [speech] * 18 + [quiet] * 21]
        return good

    monkeypatch.setitem(sys.modules, "sounddevice", SimpleNamespace(InputStream=open_stream))
    engine = voice.LocalVoiceEngine(model_dir, config=Config(mic_device="missing"))
    engine._recognizer = object()
    engine.transcribe_samples = Mock(return_value=voice.VoiceResult(True, "设置"))
    assert engine.listen_once().ok
    bad.close.assert_called_once()
    good.close.assert_called_once()


def test_pinyin_ranking():
    assert instant.rank_ocr_pinyin("社置", ["网络", "设置"]) == (1, 1.0)
    assert instant.rank_ocr_pinyin("社置", ["设置", "摄制"]) is None
    assert instant.rank_ocr_pinyin("社置", ["设置", "设置"]) is None
    assert instant.rank_ocr_pinyin("社置", ["手机"]) is None
    assert instant.rank_ocr_pinyin("首页", ["首义"]) is None  # shouye / shouyi, score 0.867
    assert instant.rank_ocr_pinyin("社", ["设"]) is None
    assert instant.rank_ocr_pinyin("山除", ["删除"]) is None
    assert instant.rank_ocr_pinyin("格试化", ["格式化"]) is None
    # One extra final 'g' changes the runner-up score without changing its initials.
    second = instant.rank_ocr_pinyin("社置中心", ["设置中兴"])
    assert 0.92 < second[1] < 1.0
    assert instant.rank_ocr_pinyin("社置中心", ["设置中心", "设置中兴"]) is None


@pytest.mark.parametrize("target, first, second, accepted", [
    ("社置", 0.89, 0.0, False), ("社置", 0.90, 0.75, True),
    ("社置", 0.90, 0.76, False), ("社置", 1.0, 0.85, False),
    ("社置页", 0.85, 0.77, True), ("社置页", 0.85, 0.78, False),
    ("社置页", 0.99, 0.85, False), ("社置页", 1.0, 0.85, True),
])
def test_pinyin_thresholds(monkeypatch, target, first, second, accepted):
    from freefall import app_index

    monkeypatch.setattr(app_index, "_ratio", Mock(side_effect=[first, first, second, second]))
    result = instant.rank_ocr_pinyin(target, ["设置", "设备"])
    assert (result is not None) == accepted


@pytest.mark.parametrize("target, risky", [
    ("退初", "退出"), ("取销", "取消"), ("中止", "终止"), ("平蔽", "屏蔽"),
    ("注消", "注销"), ("谢载", "卸载"), ("虫起", "重启"), ("官机", "关机"),
    ("知付", "支付"), ("复款", "付款"), ("转帐", "转账"),
])
def test_risky_pinyin_rejected(target, risky):
    assert instant.rank_ocr_pinyin(target, [risky]) is None
    assert instant.rank_ocr_pinyin(risky, [target]) is None


def test_high_risk_runner_up_counts_toward_margin():
    assert instant.rank_ocr_pinyin("取销", ["曲消"]) == (0, 1.0)
    assert instant.rank_ocr_pinyin("取销", ["曲消", "取消"]) is None
    assert instant.rank_ocr_pinyin("取销", ["取消", "曲消"]) is None


def test_mixed_ocr_requires_exact_ascii_segments():
    assert instant._ocr_initial("123") == instant._ocr_initial("an") == ""
    assert instant.rank_ocr_pinyin("ABC", ["abc"]) is None
    assert instant.rank_ocr_pinyin("社置USB2", ["设置usb2"]) == (0, 1.0)
    assert instant.rank_ocr_pinyin("社置USB2", ["设置USB3", "设置", "设置USB 2"]) is None
    assert instant.rank_ocr_pinyin("社置", ["设置2", "设置A", "ABC", "123"]) is None
    assert instant.rank_ocr_pinyin("社置", ["设值", "设置"]) is None


@pytest.mark.parametrize("focus", [None, (-10, 0, 601.4, 400)])
def test_rerank_continues_to_cached_fast_pass(monkeypatch, focus):
    from freefall.agents.controller import _rerank_ocr_frame
    from freefall.capture import ocr_win as ocr

    image = Image.new("RGB", (800, 600))
    monkeypatch.setattr(ocr, "_OCR_CACHE", ocr.OCRFrameCache())
    monkeypatch.setattr(ocr, "_run_winrt_pass", lambda _: [ocr.OCRBox("网络", (10, 10, 90, 40))])
    monkeypatch.setattr(ocr, "_run_rapid_pass", lambda *a, **kw: [ocr.OCRBox("设置", (10, 10, 90, 40))])
    # Populate the cache through the production scan, including the original focus key.
    ocr.search_text(image, "社置", hwnd=42, dpi_scale=1.25, focus_rect=focus)
    hit = _rerank_ocr_frame(image, "社置", hwnd=42, dpi=1.25, mode=None,
                            focus=focus, exclude=None, tier=None)
    assert hit and hit.matched_text == "设置" and hit.tier == "rapid_fast"


def test_readable_explorer_miss_skips_stale_rapid_cache(monkeypatch):
    from freefall.agents.controller import _rerank_ocr_frame
    from freefall.capture import ocr_win as ocr

    image = Image.new("RGB", (800, 600))
    cache = ocr.OCRFrameCache()
    monkeypatch.setattr(ocr, "_OCR_CACHE", cache)
    key = (42, (0, 0, 800, 600), 1, "explorer", cache.generation, None, None,
           ocr.RAPID_MAX_SIDE, image.size)
    cache.put(key, "rapid_fast", ocr.compute_frame_hash(image), [ocr.OCRBox("设置", (1, 1, 30, 30))])
    assert _rerank_ocr_frame(image, "社置", hwnd=42, dpi=1, mode="explorer", focus=None,
                             exclude=None, tier=None, readable=True) is None


@pytest.mark.parametrize("query, labels, expected", [
    ("社置", ["设置"], "设置"), ("社置", ["设置", "摄制"], None),
    ("社置USB2", ["设置usb2"], "设置usb2"), ("社置USB2", ["设置USB3"], None),
    ("社置", ["设置", "社置中心"], "社置中心"), ("山除", ["删除"], None),
])
def test_ocr_click_path(monkeypatch, query, labels, expected):
    from freefall.agents.controller import TriAgentController
    from freefall.capture import ocr_win as ocr
    from freefall.types import DisplayGeometry

    image = Image.new("RGB", (800, 600))
    display = DisplayGeometry(1, 0, 0, 800, 600, 1, True)
    capture = SimpleNamespace(grab=lambda *_: image)
    monkeypatch.setattr("freefall._win32.inspect_foreground_window",
                        lambda: SimpleNamespace(hwnd=42, pid=os.getpid() + 1))
    monkeypatch.setattr("freefall._win32._check_pid_uipi_blocked", lambda pid: False)
    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda _: display)
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda _: capture)
    monkeypatch.setattr("freefall.act.backend.make_input_backend", lambda **kw: Mock())
    monkeypatch.setattr("freefall._win32.get_active_target_window_rect", lambda: None)
    monkeypatch.setattr(ocr, "_OCR_CACHE", ocr.OCRFrameCache())
    monkeypatch.setattr(ocr, "take_prefetched_match", lambda *a: None)
    monkeypatch.setattr(ocr, "_run_winrt_pass", lambda _: [
        ocr.OCRBox(label, (10, 50 * i, 90, 50 * i + 30)) for i, label in enumerate(labels, 1)])
    monkeypatch.setattr(ocr, "_run_rapid_pass", lambda *a, **kw: [])
    result = asyncio.run(TriAgentController(Config()).run_screen_task("点击" + query, live=False))
    assert result.ok == (expected is not None)
    if expected:
        assert result.meta["matched"] == expected


def test_callback_locks_once_per_batch_and_preserves_partial_tail():
    mic = voice.WarmMicStream()
    lock = mic._pre.lock = MagicMock()
    data = np.arange(320 * (len(mic._slots) + 2) + 71, dtype=np.float32) / 100000
    mic._callback(data[:, None], data.size, None, None)
    lock.__enter__.assert_called_once()
    lock.__exit__.assert_called_once()
    assert mic._pre.total_samples == data.size
    np.testing.assert_array_equal(mic._pre.snapshot(), data[-voice.PRE_ROLL_SAMPLES:])
    assert mic.latest_rms() == pytest.approx(voice._rms(data[-71:]))
    chunks = [mic.read_chunk(0) for _ in range(250)]
    np.testing.assert_array_equal(np.concatenate(chunks), data[3 * 320:])
    assert mic.read_chunk(0) is None


def test_only_voice_requests_include_voice_constraints(monkeypatch):
    from freefall.agents import controller

    calls = []

    async def complete(spec, config, messages, **kwargs):
        calls.append([(m.role, m.content) for m in messages])
        return SimpleNamespace(provider_id="mock", model="test", text="答复", usage={})

    monkeypatch.setattr(controller.structured, "complete_text", complete)
    agent = controller.TriAgentController(Config())
    assert agent.run_llm("社置", system="原有约束", voice_input=True).ok
    assert agent.run_llm("社置", system="原有约束").ok
    assert agent.dispatch("llm", "社置", voice_input=True).ok
    assert agent.dispatch("llm", "社置").ok
    context = controller._VOICE_CONTEXT
    assert all(s in context for s in ("OCR", "活动窗口", "同音字", "不得臆造"))
    assert calls[0][0] == ("system", "原有约束\n" + context)
    assert calls[1] == [("system", "原有约束"), ("user", "社置")]
    assert calls[2][0] == ("system", context)
    assert calls[3] == [("user", "社置")]
