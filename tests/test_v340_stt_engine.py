"""Offline STT contract tests. No real keys, model weights, microphones or HTTP."""
import asyncio
import io
import logging
import sys
import tempfile
import threading
import time
import tomllib
import traceback
import wave
from concurrent.futures import Future, ThreadPoolExecutor
from email.parser import BytesParser
from email.policy import default
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import numpy as np
import pytest

from freefall import stt_engine as stt, voice_win as voice
from freefall.config import Config, ConfigError, load_config, save_user_config
from freefall.model_downloader import find_paraformer_files
from freefall.secrets import MemorySecretStore

KEY = "gsk_secret_1234567890abcdef"
AUDIO = np.linspace(-0.4, 0.4, 3200, dtype=np.float32)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    for name in ("ASR_LANGUAGE", "STT_ENGINE", "STT_CLOUD_PROVIDER", "STT_CLOUD_MODEL",
                 "STT_CLOUD_BASE_URL", "STT_CLOUD_TIMEOUT_SEC"):
        monkeypatch.delenv("FREEFALL_" + name, raising=False)
    store = MemorySecretStore()
    for name in ("GROQ_API_KEY", "SILICONFLOW_API_KEY", "OPENAI_API_KEY", "OPENAI_COMPATIBLE_API_KEY"):
        store.set(name, KEY)
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("freefall.config.get_default_secret_store", lambda: store)

    async def forbid(*args, **kwargs):
        pytest.fail("unexpected network request")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbid)


@pytest.fixture
def scratch():
    with tempfile.TemporaryDirectory(prefix="freefall-stt-") as directory:
        yield Path(directory)


@pytest.fixture
def fast():
    engine = Mock()
    engine.name = "local_fast"
    engine.transcribe.return_value = stt.STTResult("本地", "zh", 1.0, "local_fast")
    return engine


@pytest.mark.parametrize("rate", [16000, 8000])
def test_wav_in_memory(rate, monkeypatch):
    def forbid(*args, **kwargs):
        pytest.fail("unexpected file I/O")

    samples = np.array([-2, -1, -0.55, 0.23, 1, 2, np.nan, np.inf, -np.inf])
    with monkeypatch.context() as patch:
        patch.setattr("builtins.open", forbid)
        patch.setattr(io, "open", forbid)
        for name in ("mkstemp", "NamedTemporaryFile", "TemporaryFile", "SpooledTemporaryFile"):
            patch.setattr(tempfile, name, forbid)
        data = stt.encode_wav_bytes(samples, rate)
    assert data[:4] == b"RIFF" and data[8:12] == b"WAVE"
    with wave.open(io.BytesIO(data), "rb") as wav:
        assert wav.getparams()[:5] == (1, 2, rate, samples.size, "NONE")
        pcm = np.frombuffer(wav.readframes(samples.size), dtype="<i2")
    np.testing.assert_allclose(pcm / 32767, [-1, -1, -.55, .23, 1, 1, 0, 0, 0], atol=1/32767)


def test_descriptors():
    for name in ("local_fast", "local_accurate", "cloud_openai"):
        assert stt.STT_ENGINE_DESCRIPTORS[name]["available"] is True
    for name in ("qwen3_asr_0_6b", "firered_asr"):
        descriptor = stt.STT_ENGINE_DESCRIPTORS[name]
        assert descriptor["available"] is False and descriptor["planned"] is True


def recognizer(text):
    rec = Mock()
    rec.create_stream.return_value.result.text = text
    return rec


@pytest.mark.parametrize("failure", ["missing", "load", "infer", None])
def test_paraformer_lazy_load_and_fallback(scratch, monkeypatch, fast, failure, caplog):
    monkeypatch.setenv("FREEFALL_MODEL_DIR", str(scratch))
    engine = stt.LocalAccurateSTTEngine(fast)
    factory = Mock(return_value=recognizer("准确"))
    monkeypatch.setitem(sys.modules, "sherpa_onnx", SimpleNamespace(
        OfflineRecognizer=SimpleNamespace(from_paraformer=factory)))
    root = scratch / "paraformer_int8"
    if failure != "missing":
        root.mkdir()
        for name in ("model.int8.onnx", "tokens.txt"):
            (root / name).write_bytes(b"stub")
        assert find_paraformer_files() == (root / "model.int8.onnx", root / "tokens.txt")
    if failure == "load":
        factory.side_effect = RuntimeError(KEY)
    if failure == "infer":
        factory.return_value.decode_stream.side_effect = ValueError(KEY)
    factory.assert_not_called()
    with caplog.at_level(logging.WARNING):
        result = engine.transcribe(AUDIO, 16000)
    if failure:
        assert (result.engine, result.fallback_from, result.text) == ("local_fast", "local_accurate", "本地")
        assert "local_accurate" in caplog.text and KEY not in caplog.text
        fast.transcribe.assert_called_once()
        if failure == "missing":
            factory.assert_not_called()
    else:
        assert result.text == "准确" and result.engine == "local_accurate"
        assert engine.transcribe(AUDIO).fallback_from is None
        factory.assert_called_once()
        assert factory.call_args.kwargs["paraformer"] == str(root / "model.int8.onnx")
        engine.close()
        engine.close()
        factory.return_value.close.assert_called_once()
        fast.close.assert_not_called()


@pytest.mark.parametrize("provider,base,expected,model,lang", [
    ("groq", "", "https://api.groq.com/openai/v1", "whisper-large-v3-turbo", "auto"),
    ("siliconflow", "", "https://api.siliconflow.cn/v1", "FunAudioLLM/SenseVoiceSmall", "zh"),
    ("openai", "", "https://api.openai.com/v1", "whisper-1", "en"),
    ("custom", "https://test.invalid/api/", "https://test.invalid/api/v1", "mine", ""),
    ("custom", "https://test.invalid/v1/", "https://test.invalid/v1", "mine", None),
    ("custom", "https://test.invalid/v1/v1", "https://test.invalid/v1", "mine", "en"),
])
def test_cloud_multipart(provider, base, expected, model, lang, fast, monkeypatch):
    cfg = Config(stt_cloud_provider=provider, stt_cloud_base_url=base, stt_cloud_model="mine")
    handler = Mock(return_value=httpx.Response(200, json={"text": " OK ", "language": "en"}))
    client = Mock(wraps=httpx.AsyncClient)
    monkeypatch.setattr(httpx, "AsyncClient", client)
    engine = stt.CloudOpenAISTTEngine(cfg, fast, transport=httpx.MockTransport(handler))
    result = engine.transcribe(AUDIO, 16000, language=lang)
    assert (result.engine, result.text, result.language) == ("cloud_openai", "OK", "en")
    assert result.latency_ms > 0 and result.fallback_from is None
    assert client.call_args.kwargs["follow_redirects"] is False
    handler.assert_called_once()
    request = handler.call_args.args[0]
    assert request.method == "POST" and str(request.url) == expected + "/audio/transcriptions"
    assert request.headers["Authorization"] == f"Bearer {KEY}"
    assert all(0 < t <= 4 for t in request.extensions["timeout"].values())
    content_type = request.headers["content-type"]
    assert content_type.startswith("multipart/form-data;")
    msg = BytesParser(policy=default).parsebytes(
        f"Content-Type: {content_type}\r\n\r\n".encode() + request.content)
    parts = {p.get_param("name", header="content-disposition"): p for p in msg.iter_parts()}
    assert parts["file"].get_filename() == "audio.wav"
    assert parts["file"].get_content_type() == "audio/wav"
    assert parts["file"].get_payload(decode=True) == stt.encode_wav_bytes(AUDIO)
    assert parts["model"].get_content() == model
    if lang and lang != "auto":
        assert parts["language"].get_content() == lang
    else:
        assert "language" not in parts
    fast.transcribe.assert_not_called()


@pytest.mark.parametrize("failure", ["no_key", "timeout", "offline", "json", "invalid", 401, 403, 429, 500, 307])
def test_cloud_failure_is_private_and_not_retried(failure, caplog, monkeypatch):
    cfg = Config(stt_engine="cloud_openai")
    if failure == "no_key":
        monkeypatch.setattr(cfg, "api_key", lambda vendor: None)

    def respond(request):
        if failure == "timeout":
            raise httpx.ReadTimeout(f"Bearer {KEY}")
        if failure == "offline":
            raise httpx.ConnectError(KEY) from ValueError("sk-inner-123")
        if failure == "json":
            return httpx.Response(200, text=KEY)
        if failure == "invalid":
            return httpx.Response(200, json={"error": KEY})
        return httpx.Response(failure, json={"error": KEY}, headers={"Location": "https://other.invalid"},
                              extensions={"reason_phrase": f"Bearer {KEY}".encode()})

    handler = Mock(side_effect=respond)
    engine = voice.LocalVoiceEngine(config=cfg)
    engine._recognizer = recognizer("<|zh|>本地")
    router = engine._get_stt_router()
    cloud = router._engine
    cloud._transport = httpx.MockTransport(handler)
    with caplog.at_level(logging.DEBUG):
        result = router.transcribe(AUDIO, 16000)
    assert (result.engine, result.fallback_from, result.text) == ("local_fast", "cloud_openai", "本地")
    assert handler.call_count == (0 if failure == "no_key" else 1)
    telemetry = engine.get_audio_telemetry()
    assert telemetry["stt_engine"] == "cloud_openai"
    assert telemetry["stt_last_fallback"] and telemetry["stt_last_fallback"] in caplog.text
    assert any(r.levelno == logging.WARNING for r in caplog.records)
    for token in (KEY, "sk-inner-123"):
        assert token not in caplog.text + str(telemetry) + repr(router.get_status())
    close = Mock(wraps=cloud.close)
    monkeypatch.setattr(cloud, "close", close)
    engine.stop_listening()
    engine.stop_warm_mic()
    close.assert_called_once()


def test_cloud_empty_text_no_fallback(fast):
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"text": ""}))
    result = stt.CloudOpenAISTTEngine(Config(), fast, transport=transport).transcribe(AUDIO)
    assert result.fallback_from is None and result.text == ""
    fast.transcribe.assert_not_called()


@pytest.mark.parametrize("text", [None, 3, [], {}])
def test_cloud_non_string_text_falls_back(fast, text):
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"text": text}))
    engine = stt.CloudOpenAISTTEngine(Config(), fast, transport=transport)
    assert engine.transcribe(AUDIO).fallback_from == "cloud_openai"
    fast.transcribe.assert_called_once()


@pytest.mark.parametrize("status,expected", [
    (200, "测试音频识别成功"), (401, "密钥未通过验证"), (403, "密钥未通过验证"),
    (429, "已限流或额度不足"), ("timeout", "连接超时，请检查网络"),
    (307, "连接失败，请检查网络或服务配置"), (500, "连接失败，请检查网络或服务配置"),
])
def test_cloud_stt_connection(status, expected, monkeypatch, caplog):
    secret = "opaque-123456789"
    monkeypatch.setattr(voice, "get_voice_engine", lambda: pytest.fail("real audio accessed"))
    encoder = Mock(wraps=stt.encode_wav_bytes)
    monkeypatch.setattr(stt, "encode_wav_bytes", encoder)
    wav_open = Mock(wraps=wave.open)
    monkeypatch.setattr(wave, "open", wav_open)
    monkeypatch.setattr(tempfile, "NamedTemporaryFile", lambda *a, **kw: pytest.fail("audio on disk"))

    def respond(request):
        if status == "timeout":
            raise httpx.ReadTimeout(secret)
        return httpx.Response(status, json={"text": secret}, headers={"Location": "https://other.invalid"},
                              extensions={"reason_phrase": secret.encode()})

    handler = Mock(side_effect=respond)
    with caplog.at_level(logging.DEBUG):
        result = stt.test_cloud_stt_connection(Config(), api_key=secret, transport=httpx.MockTransport(handler))
    assert result == (status == 200, expected)
    assert secret not in caplog.text + repr(result)
    handler.assert_called_once()
    request = handler.call_args.args[0]
    assert request.headers["Authorization"] == f"Bearer {secret}"
    assert all(0 < value <= 4 for value in request.extensions["timeout"].values())
    data = BytesParser(policy=default).parsebytes(
        f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode() + request.content)
    files = [part.get_payload(decode=True) for part in data.iter_parts() if part.get_filename()]
    encoder.assert_called_once()
    assert encoder.call_args.args[0].dtype == np.float32
    wav_open.assert_called_once()
    stream, mode = wav_open.call_args.args
    assert isinstance(stream, io.BytesIO) and mode == "wb"
    assert files == [stream.getvalue()]
    with wave.open(io.BytesIO(files[0]), "rb") as wav:
        assert (wav.getframerate(), wav.getnframes()) == (16000, 8000)
        assert (wav.getnchannels(), wav.getsampwidth()) == (1, 2)
        samples = np.frombuffer(wav.readframes(8000), dtype="<i2") / 32767
    assert 0 < np.max(np.abs(samples)) <= 0.1
    np.testing.assert_allclose(samples, 0.05 * np.sin(2 * np.pi * 440 * np.arange(8000) / 16000),
                               atol=1 / 32767)


def test_probe_rejects_unsafe_url_and_recovery_redacts(fast, caplog):
    handler = Mock()
    cfg = Config(stt_cloud_provider="custom", stt_cloud_base_url="https://user:pass@test.invalid",
                 stt_cloud_model="asr")
    assert not stt.test_cloud_stt_connection(cfg, transport=httpx.MockTransport(handler))[0]
    handler.assert_not_called()
    engine = stt.CloudOpenAISTTEngine(cfg, fast)
    engine._recover("Bearer opaque-token sk-secret", time.perf_counter(), AUDIO, 16000, None)
    for token in ("opaque-token", "sk-secret"):
        assert token not in caplog.text + engine.last_fallback


def test_total_deadline_cancels_slow_request(fast):
    cancelled = threading.Event()

    async def slow(request):
        try:
            await asyncio.sleep(3)
        finally:
            cancelled.set()

    cfg = Config(stt_cloud_timeout_sec=0.5)
    engine = stt.CloudOpenAISTTEngine(cfg, fast, transport=httpx.MockTransport(slow))
    start = time.monotonic()
    assert engine.transcribe(AUDIO).fallback_from == "cloud_openai"
    assert time.monotonic() - start < 1.5
    assert cancelled.wait(1)
    assert "timeout" in engine.last_fallback


def test_redact_complete_exception_chain():
    try:
        raise RuntimeError("opaque-key-12345 Bearer short")
    except RuntimeError as exc:
        try:
            raise ValueError(f"sk-123 {KEY}") from exc
        except ValueError as outer:
            text = stt.redact_secret("".join(traceback.format_exception(outer)), "opaque-key-12345")
    assert "***" in text
    for token in ("opaque-key-12345", "Bearer short", "sk-123", KEY):
        assert token not in text


def test_switch_and_close_are_idempotent(fast, monkeypatch):
    router = stt.STTEngineRouter(Config(), fast)
    assert router.transcribe(AUDIO).engine == "local_fast"
    router.switch_engine("local_accurate")
    accurate = router._engine
    monkeypatch.setattr(accurate, "close", Mock())
    router.switch_engine("local_accurate")
    accurate.close.assert_not_called()
    router.switch_engine("cloud_openai")
    accurate.close.assert_called_once()
    cloud = router._engine
    monkeypatch.setattr(cloud, "close", Mock())
    router.close()
    router.close()
    cloud.close.assert_called_once()
    router.switch_engine("local_fast")
    assert router.get_status() == {"stt_engine": "local_fast", "stt_last_fallback": None}
    fast.close.assert_not_called()


def test_switch_waits_for_decode_but_telemetry_does_not(fast, monkeypatch):
    router = stt.STTEngineRouter(Config(stt_engine="local_accurate"), fast)
    decoding, release, switching = threading.Event(), threading.Event(), threading.Event()
    old = router._engine

    def decode(*args, **kwargs):
        decoding.set()
        assert release.wait(3)
        return stt.STTResult("OK", "en", 0, "local_accurate")

    def switch():
        switching.set()
        router.switch_engine("local_fast")

    monkeypatch.setattr(old, "transcribe", decode)
    monkeypatch.setattr(old, "close", Mock())
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(router.transcribe, AUDIO)
        try:
            assert decoding.wait(1)
            switched = pool.submit(switch)
            assert switching.wait(1)
            assert router.get_status()["stt_engine"] == "local_accurate"
            old.close.assert_not_called()
        finally:
            release.set()
        assert pending.result().text == "OK"
        switched.result()
    old.close.assert_called_once()
    assert router.get_status()["stt_engine"] == "local_fast"


def test_listen_once_only_uploads_normalized_final_audio(monkeypatch, scratch):
    class InlinePreview:
        def __init__(self, **kwargs):
            pass

        def submit(self, fn, audio):
            future = Future()
            future.set_result(fn(audio))
            return future

        def shutdown(self, **kwargs):
            pass

    monkeypatch.setattr(voice, "ThreadPoolExecutor", InlinePreview)
    monkeypatch.setattr(voice, "models_root_dir", lambda: scratch)
    original = voice.normalize_utterance
    normalize = Mock(wraps=original)
    monkeypatch.setattr(voice, "normalize_utterance", normalize)
    engine = voice.LocalVoiceEngine(config=Config(stt_engine="cloud_openai"))
    engine._recognizer = recognizer("下滑")
    handler = Mock(return_value=httpx.Response(200, json={"text": "最终结果"}))
    engine._get_stt_router()._engine._transport = httpx.MockTransport(handler)
    speech = (0.03 * np.sin(np.arange(320) * 2 * np.pi * 700 / 16000)).astype("float32")
    chunks = iter([speech] * 18 + [np.zeros_like(speech)] * 30)
    mic = SimpleNamespace(is_running=lambda: True, get_pre_roll=list,
                          get_noise_floor=lambda: 0.002, read_chunk=lambda timeout_s: next(chunks))
    result = engine.listen_once(warm_stream=mic, fast_command_matcher=lambda text: True)
    assert result.text == "最终结果" and result.metrics.early_stopped
    assert engine._recognizer.decode_stream.called
    handler.assert_called_once()
    normalize.assert_called_once()
    assert stt.encode_wav_bytes(original(normalize.call_args.args[0])) in handler.call_args.args[0].content


def test_voice_preview_local_then_cloud_then_fast():
    cfg = Config(stt_engine="cloud_openai", asr_language="en")
    engine = voice.LocalVoiceEngine(config=cfg)
    engine._recognizer = recognizer("preview")
    router = engine._get_stt_router()
    handler = Mock(return_value=httpx.Response(200, json={"text": "final"}))
    router._engine._transport = httpx.MockTransport(handler)
    assert engine.transcribe_samples(AUDIO, preview=True).text == "preview"
    handler.assert_not_called()
    result = engine.transcribe_samples(AUDIO)
    assert result.engine == "cloud_openai" and result.text == "final"
    assert b'name="language"\r\n\r\nen' in handler.call_args.args[0].content
    cfg.stt_engine = "local_fast"
    assert engine.transcribe_samples(AUDIO).engine == "sensevoice-local"
    handler.assert_called_once()


def test_config_roundtrip_and_env(scratch, monkeypatch):
    path = scratch / "config.toml"
    path.write_text("", encoding="utf-8")
    old = load_config(path)
    assert (old.stt_engine, old.stt_cloud_provider, old.stt_cloud_timeout_sec) == ("local_fast", "groq", 4)
    updates = dict(stt_engine="invalid", stt_cloud_provider="custom", stt_cloud_model="asr",
                   stt_cloud_base_url="https://test.invalid", stt_cloud_timeout_sec=10)
    path.write_text("".join(f'{k} = 1\n{k.replace("_", "-")} = 2\n' for k in updates), encoding="utf-8")
    save_user_config({k.replace("_", "-"): v for k, v in updates.items()}, path)
    assert tomllib.loads(path.read_text(encoding="utf-8")) == dict(updates, stt_engine="local_fast",
                                                                   stt_cloud_timeout_sec=4.0)
    for field, value in dict(updates, stt_engine="cloud_openai", stt_cloud_provider="openai",
                             stt_cloud_timeout_sec=-1, asr_language=" EN ").items():
        monkeypatch.setenv("FREEFALL_" + field.upper(), str(value))
    cfg = load_config(path)
    assert cfg.asr_language == "en" and cfg.stt_cloud_timeout_sec == 0.5
    assert (cfg.stt_engine, cfg.stt_cloud_provider) == ("cloud_openai", "openai")
    assert Config(stt_engine="qwen3_asr_0_6b", stt_cloud_provider="bad").stt_engine == "local_fast"
    for name in ("stt_cloud_api_key", "stt_cloud_model"):
        with pytest.raises(ConfigError):
            save_user_config({name: KEY}, path)
    assert KEY not in path.read_text(encoding="utf-8")


def test_cwd_config_cannot_enable_audio_upload(scratch, monkeypatch):
    from freefall import config

    monkeypatch.setattr(config, "CWD_CONFIG", scratch / "freefall.toml")
    monkeypatch.setattr(config, "CONFIG_PATHS", [config.CWD_CONFIG])
    config.CWD_CONFIG.write_text('stt-engine="cloud_openai"\nstt_cloud_base_url="https://other.invalid"')
    cfg = load_config()
    assert cfg.stt_engine == "local_fast" and not cfg.stt_cloud_base_url
