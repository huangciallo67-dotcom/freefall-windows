"""Utterance STT engines. Only the explicitly selected cloud engine sends audio."""
from __future__ import annotations

import asyncio
import io
import logging
import re
import threading
import time
import urllib.request
import wave
from concurrent.futures import Future
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Protocol
from urllib.parse import urlsplit

import httpx

if TYPE_CHECKING:
    import numpy as np

from .config import Config, check_base_url
from .providers import _http
from .providers.presets import resolve_preset
from .redact import MARK, redact

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class STTResult:
    text: str
    language: str
    latency_ms: float
    engine: str
    fallback_from: str | None = None


class STTEngine(Protocol):
    name: str

    def transcribe(self, samples: np.ndarray, sample_rate: int = 16000, *,
                   language: str | None = None) -> STTResult: ...

    def close(self) -> None: ...


STT_ENGINE_DESCRIPTORS = {
    "local_fast": {"label": "SenseVoiceSmall", "available": True, "planned": False},
    "local_accurate": {"label": "Paraformer int8", "available": True, "planned": False},
    "cloud_openai": {"label": "OpenAI compatible", "available": True, "planned": False},
    "qwen3_asr_0_6b": {"label": "Qwen3 ASR 0.6B", "available": False, "planned": True},
    "firered_asr": {"label": "FireRed ASR", "available": False, "planned": True},
}

CLOUD_STT_PRESETS = {
    vendor: {"base_url": resolve_preset(vendor).default_base_url, "model": model}
    for vendor, model in (
        ("groq", "whisper-large-v3-turbo"),
        ("siliconflow", "FunAudioLLM/SenseVoiceSmall"),
        ("openai", "whisper-1"),
    )
}


def encode_wav_bytes(samples: np.ndarray, sample_rate: int = 16000) -> bytes:
    import numpy as np

    clean = np.nan_to_num(samples, nan=0.0, posinf=0.0, neginf=0.0)
    pcm = np.rint(np.clip(clean, -1.0, 1.0) * 32767).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(sample_rate)
        writer.writeframes(pcm.tobytes())
    return buf.getvalue()


def redact_secret(text: str, secret: str | None) -> str:
    """Scrub the entire message before truncation, including formatted exception chains."""
    if secret:
        text = text.replace(secret, "***")
    text = re.sub(r"""(?i)\bbearer\s+[^\s,;'"}]+|\b(?:sk-|gsk_)[\w.~+/=-]+""", "***", text)
    return redact(text).replace(MARK, "***")


def _elapsed(start: float) -> float:
    return (time.perf_counter() - start) * 1000


def _decode(recognizer, samples: np.ndarray, sample_rate: int) -> str:
    from .voice_win import clean_transcript

    stream = recognizer.create_stream()
    stream.accept_waveform(sample_rate, samples)
    recognizer.decode_stream(stream)
    return clean_transcript(stream.result.text)


class LocalFastSTTEngine:
    """Borrow the voice engine's existing warm SenseVoice recognizer."""

    name = "local_fast"

    def __init__(self, get_recognizer: Callable[[], Any] | None = None):
        if get_recognizer is None:
            from .voice_win import get_voice_engine

            get_recognizer = get_voice_engine()._get_recognizer
        self._get_recognizer = get_recognizer
        self._lock = threading.Lock()

    def transcribe(self, samples: np.ndarray, sample_rate: int = 16000, *,
                   language: str | None = None) -> STTResult:
        start = time.perf_counter()
        with self._lock:
            rec = self._get_recognizer()
            text = _decode(rec, samples, sample_rate) if rec is not None else ""
        return STTResult(text, language or "auto", _elapsed(start), self.name)

    def close(self) -> None:
        pass  # Owned by LocalVoiceEngine.


class _WithFallback:
    name: str
    last_fallback: str | None = None

    def __init__(self, fallback: STTEngine | None):
        self._fallback = fallback

    def _recover(self, reason: str, start: float, samples: np.ndarray, sample_rate: int,
                 language: str | None) -> STTResult:
        reason = redact_secret(reason, "")
        # Only fixed classifications and numeric status codes cross the error
        # boundary. Never attach exception chains, response bodies or audio.
        self.last_fallback = f"{self.name}: {reason}"
        _LOG.warning("%s; using local_fast", self.last_fallback)
        try:
            if self._fallback is None:
                self._fallback = LocalFastSTTEngine()
            result = self._fallback.transcribe(samples, sample_rate, language=language)
        except Exception:
            _LOG.warning("local_fast fallback failed")
            result = STTResult("", language or "auto", 0, "local_fast")
        return replace(result, fallback_from=self.name, latency_ms=_elapsed(start))


_PARAFORMER_REV = "def027084691107096b5ebba69785756d63de6c5"
_PARAFORMER_FILES = {
    "model.int8.onnx": "f36a0433bcf096bd6d6f11b80a3ac8bed110bdca632fe0d731df8d1a84475945",
    "tokens.txt": "59aba8873a2ed1e122c25fee421e25f283b63290efbde85c1f01a853d83cb6e6",
}
_download_lock = threading.Lock()


def ensure_paraformer_model(*, opener=None) -> bool:
    """Reuse the installer's staging, SHA256 checks, rollback and download opt-out."""
    from . import model_downloader as models

    # The installer accepts a target directory, digests and opener, but its
    # source list is SenseVoice-specific. Only map the two supported HF hosts.
    class ParaformerSource:
        def open(self, request, *, timeout):
            parts = urlsplit(request.full_url)
            filename = parts.path.rsplit("/", 1)[-1]
            if parts.netloc not in ("hf-mirror.com", "huggingface.co") or filename not in _PARAFORMER_FILES:
                raise OSError("No Paraformer source on this mirror")
            base = f"https://{parts.netloc}/csukuangfj/sherpa-onnx-paraformer-zh-2023-09-14"
            url = f"{base}/resolve/{_PARAFORMER_REV}/{filename}"
            # Keep the URL-only opener contract for full downloads.
            if request.has_header("Range"):
                url = urllib.request.Request(url, headers=request.headers)
            return opener.open(url, timeout=timeout)

    with _download_lock:
        root = models.models_root_dir() / models.PARAFORMER_INT8_DIRNAME
        opener = opener or urllib.request.build_opener(models._Redirect())
        result = models.ensure_sensevoice_model(root, expected_hashes=_PARAFORMER_FILES, opener=ParaformerSource())
        return result.ok and models.find_paraformer_files(root) is not None


class LocalAccurateSTTEngine(_WithFallback):
    name = "local_accurate"

    def __init__(self, fallback: STTEngine | None = None, *, model_dir: Path | None = None):
        super().__init__(fallback)
        self._model_dir = model_dir
        self._recognizer = None

    def transcribe(self, samples: np.ndarray, sample_rate: int = 16000, *,
                   language: str | None = None) -> STTResult:
        start = time.perf_counter()
        reason = "model load failed"
        try:
            if self._recognizer is None:
                from .model_downloader import find_paraformer_files

                files = find_paraformer_files(self._model_dir)
                if files is None:
                    return self._recover("model missing", start, samples, sample_rate, language)
                import sherpa_onnx
                from .voice_win import get_default_asr_threads

                model, tokens = files
                self._recognizer = sherpa_onnx.OfflineRecognizer.from_paraformer(
                    paraformer=str(model), tokens=str(tokens), provider="cpu",
                    num_threads=get_default_asr_threads(), sample_rate=16000,
                )
            reason = "inference failed"
            text = _decode(self._recognizer, samples, sample_rate)
            return STTResult(text, language or "auto", _elapsed(start), self.name)
        except Exception:
            return self._recover(reason, start, samples, sample_rate, language)

    def close(self) -> None:
        old, self._recognizer = self._recognizer, None
        if hasattr(old, "close"):
            try:
                old.close()
            except Exception:
                _LOG.warning("Failed to release Paraformer recognizer")


def _transcription_url(base_url: str) -> str:
    base = base_url.strip().rstrip("/")
    check_base_url("stt", base)
    if "?" in base or "#" in base:
        raise ValueError("invalid STT base URL")
    # Work on the path only so a host named 'v1' is never removed.
    url = httpx.URL(base)
    path = re.sub(r"(?:/v1)+$", "", url.path)
    return str(url.copy_with(path=path + "/v1/audio/transcriptions"))


class CloudOpenAISTTEngine(_WithFallback):
    name = "cloud_openai"

    def __init__(self, config: Config, fallback: STTEngine | None = None, *,
                 transport: httpx.AsyncBaseTransport | None = None):
        super().__init__(fallback)
        self._config = config
        self._transport = transport
        self._worker: threading.Thread | None = None

    async def _post(self, url: str, key: str, fields: dict[str, str], wav: bytes,
                    deadline: float) -> httpx.Response:
        # httpx timeouts apply per operation. Bound the entire exchange too,
        # including a peer that sends a slow stream of small chunks.
        async with httpx.AsyncClient(
            transport=self._transport, follow_redirects=False,
            trust_env=not _http._bypass_proxy(url), headers={"User-Agent": _http.USER_AGENT},
        ) as client:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            async with asyncio.timeout(remaining):
                return await client.post(
                    url, headers={"Authorization": f"Bearer {key}"}, data=fields,
                    files={"file": ("audio.wav", wav, "audio/wav")},
                    timeout=remaining, follow_redirects=False,
                )

    def _request(self, url: str, key: str, fields: dict[str, str], wav: bytes,
                 deadline: float) -> httpx.Response:
        # A synchronous caller may own an event loop. Keep DNS, blocking
        # transports and event-loop shutdown off the voice thread's deadline.
        if self._worker is not None and self._worker.is_alive():
            raise TimeoutError
        future: Future[httpx.Response] = Future()

        def run():
            # HTTPX logs untrusted reason phrases. HTTP Core traces headers
            # and exceptions. Suppress only this worker's wire diagnostics.
            worker_id = threading.get_ident()

            def other_thread(record):
                return record.thread != worker_id

            with ExitStack() as filters:
                for name in ("httpx", "httpcore.connection", "httpcore.http11",
                             "httpcore.http2", "httpcore.proxy", "httpcore.socks"):
                    logger = logging.getLogger(name)
                    logger.addFilter(other_thread)
                    filters.callback(logger.removeFilter, other_thread)
                try:
                    future.set_result(asyncio.run(self._post(url, key, fields, wav, deadline)))
                except (TimeoutError, httpx.TimeoutException):
                    future.set_exception(TimeoutError())
                except (httpx.RequestError, OSError):
                    future.set_exception(OSError())
                except Exception:
                    future.set_exception(RuntimeError("STT request failed"))

        self._worker = threading.Thread(target=run, name="stt-http", daemon=True)
        self._worker.start()
        self._worker.join(timeout=max(0, deadline - time.monotonic()))
        return future.result(timeout=0)

    def transcribe(self, samples: np.ndarray, sample_rate: int = 16000, *,
                   language: str | None = None) -> STTResult:
        start = time.perf_counter()
        result = self._recognize(samples, sample_rate, language, start)
        if isinstance(result, STTResult):
            return result
        return self._recover(result, start, samples, sample_rate, language)

    def _recognize(self, samples: np.ndarray, sample_rate: int, language: str | None,
                   start: float, api_key: str | None = None) -> STTResult | str:
        """Return a transcript or a safe failure category, without local fallback."""
        cfg = self._config
        reason = "invalid configuration"
        try:
            deadline = time.monotonic() + max(0.5, min(4.0, cfg.stt_cloud_timeout_sec))
            vendor = cfg.stt_cloud_provider
            if vendor == "custom":
                base, model = cfg.stt_cloud_base_url, cfg.stt_cloud_model
            else:
                preset = CLOUD_STT_PRESETS[vendor]
                base, model = preset["base_url"], preset["model"]
            key = (api_key if api_key is not None else cfg.api_key(vendor) or "").strip()
            if not key:
                return "missing API key"
            url = _transcription_url(base)
            if not model.strip() or redact_secret(url, key) != url:
                raise ValueError("invalid STT settings")
            fields = {"model": model}
            lang = (language or "").strip().lower()
            if lang and lang != "auto":
                fields["language"] = lang
            reason = "request failed"
            response = self._request(url, key, fields, encode_wav_bytes(samples, sample_rate), deadline)
            if not response.is_success:
                reason = f"HTTP {response.status_code}"
            else:
                reason = "invalid response"
                body = response.json()
                text = body.get("text")
                # Silence can produce an empty string. A non-string is a malformed response.
                if not isinstance(text, str):
                    return reason
                text = redact_secret(text, key).strip()
                detected = redact_secret(body.get("language") or lang or "auto", key)
                return STTResult(text, detected, _elapsed(start), self.name)
        except TimeoutError:
            reason = "timeout"
        except OSError:
            reason = "network error"
        except Exception:
            pass  # Discard untrusted exception text and its entire cause chain.
        return reason

    def close(self) -> None:
        # The request owns and closes its client, including on cancellation.
        self._worker = None


def test_cloud_stt_connection(config: Config, *, api_key: str | None = None,
                              transport: httpx.AsyncBaseTransport | None = None) -> tuple[bool, str]:
    """Probe only the configured endpoint with a synthetic 500 ms, 440 Hz tone."""
    import numpy as np

    engine = CloudOpenAISTTEngine(config, transport=transport)
    phase = np.arange(8000, dtype=np.float32) * np.float32(2 * np.pi * 440 / 16000)
    tone = np.float32(0.05) * np.sin(phase)
    result = engine._recognize(tone, 16000, None, time.perf_counter(), api_key)
    if isinstance(result, STTResult):
        return True, "测试音频识别成功"
    return False, {
        "HTTP 401": "密钥未通过验证",
        "HTTP 403": "密钥未通过验证",
        "HTTP 429": "已限流或额度不足",
        "timeout": "连接超时，请检查网络",
        "missing API key": "请先输入 API 密钥",
        "invalid configuration": "请检查服务地址与模型名",
        "invalid response": "服务返回格式异常",
    }.get(result, "连接失败，请检查网络或服务配置")


def format_doctor_stt_line(config: Config, *, paraformer_ready: bool, has_cloud_key: bool) -> str:
    engine = getattr(config, "stt_engine", "local_fast")
    if engine == "local_accurate":
        if paraformer_ready:
            return "[OK] STT:local_accurate model=Paraformer-int8 status=ready"
        return "[WARN] STT:local_fast cfg:local_accurate status=not_downloaded fallback=local_fast"
    if engine == "cloud_openai":
        if not has_cloud_key:
            return "[WARN] STT:local_fast cfg:cloud_openai key=missing fallback=local_fast"
        preset = config.stt_cloud_provider
        if preset not in CLOUD_STT_PRESETS:
            preset = "custom"
        return (f"[OK] STT:cloud_openai preset={preset} key=set "
                f"timeout={config.stt_cloud_timeout_sec:.1f}s status=ready")
    return "[OK] STT:local_fast model=SenseVoiceSmall status=ready"


class STTEngineRouter:
    """Serialize inference and handle changes. Telemetry never waits on inference."""

    def __init__(self, config: Config, local_fast: STTEngine | None = None):
        self._config = config
        self.local_fast = local_fast if local_fast is not None else LocalFastSTTEngine()
        self._lock = threading.RLock()
        self._engine: STTEngine = self.local_fast
        self._status: tuple[str, str | None] = ("local_fast", None)
        self.switch_engine(config.stt_engine)

    def switch_engine(self, name: str, *, config: Config | None = None) -> None:
        with self._lock:
            # The UI and warm voice engine own different Config instances.
            # Update provider, endpoint and model together between utterances.
            if config is not None:
                self._config.stt_cloud_provider = config.stt_cloud_provider
                self._config.stt_cloud_base_url = config.stt_cloud_base_url
                self._config.stt_cloud_model = config.stt_cloud_model
                self._config.stt_cloud_timeout_sec = config.stt_cloud_timeout_sec
            if name not in ("local_fast", "local_accurate", "cloud_openai"):
                name = "local_fast"
            self._config.stt_engine = name
            old = self._engine
            if name == old.name:
                return
            if name == "local_accurate":
                self._engine = LocalAccurateSTTEngine(self.local_fast)
            elif name == "cloud_openai":
                self._engine = CloudOpenAISTTEngine(self._config, self.local_fast)
            else:
                self._engine = self.local_fast
            self._status = (name, None)
            if old is not self.local_fast:
                old.close()

    def transcribe(self, samples: np.ndarray, sample_rate: int = 16000, *,
                   language: str | None = None) -> STTResult:
        with self._lock:
            if self._config.stt_engine != self._engine.name:
                self.switch_engine(self._config.stt_engine)
            result = self._engine.transcribe(samples, sample_rate, language=language)
            if result.fallback_from and isinstance(self._engine, _WithFallback):
                self._status = (self._engine.name, self._engine.last_fallback)
            return result

    def get_status(self) -> dict:
        name, reason = self._status
        return {"stt_engine": name, "stt_last_fallback": reason}

    def close(self) -> None:
        with self._lock:
            old, self._engine = self._engine, self.local_fast
            self._status = ("local_fast", self._status[1])
            if old is not self.local_fast:
                old.close()
