"""Local Admin-safe Chinese/English microphone voice recognition for Freefall Windows.

Why not Win+H?
On Windows 11, Win+H (`TextInputHost.exe`) runs at Medium/AppContainer integrity and is
blocked by Windows UIPI from typing into Administrator windows (which Freefall needs to
click elevated PC games/launchers like Hypergryph / Arknights). Win+H also steals focus
from games.

This module records 16 kHz mono audio directly from the default Windows microphone with
Silero or adaptive spectral VAD and 288ms pre-roll
and transcribes locally in ~0.12s using `sherpa-onnx` SenseVoiceSmall (int8 ONNX,
zh/en/ja/ko/yue), with automatic offline `System.Speech` (`zh-CN`) fallback.
"""
from __future__ import annotations

import atexit
import collections
import os
import logging
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from typing import TYPE_CHECKING, Any, Callable, Literal

from .paths import legacy_sensevoice_model_dir, models_root_dir, sensevoice_model_dir

if TYPE_CHECKING:
    import numpy as np
    from .config import Config
    from .stt_engine import STTEngineRouter

SAMPLE_RATE = 16000
DEFAULT_END_SILENCE_S: float = 0.42
DEFAULT_EARLY_STOP_SILENCE_S: float = 0.26
PENDING_VERB_END_SILENCE_S: float = 0.75
PREVIEW_NEW_VOICE_MS: int = 180
PREVIEW_SILENCE_MS: int = 140
PREVIEW_INFLIGHT_GRACE_S: float = 0.12
VAD_ONSET_BAND_RATIO: float = 0.50
VAD_SUSTAIN_BAND_RATIO: float = 0.40
VAD_SUSTAIN_RMS_FACTOR: float = 0.80
VAD_SUSTAIN_FLOOR_MULT: float = 1.60
VAD_WEAK_HANGOVER_MS: int = 200

CHUNK_MS = 20
CHUNK_SAMPLES = SAMPLE_RATE * CHUNK_MS // 1000
SILERO_FRAME = 512
PRE_ROLL_SAMPLES = 9 * SILERO_FRAME
VadBackend = Literal["silero", "energy_fallback"]
_LOG = logging.getLogger(__name__)

_SPECIAL_TAG_RE = re.compile(r"<\|[^|]+\|>")
_FILLER_NOISE = frozenset({"啊", "嗯", "哦", "呃", "哎", "喂", "哈", "嘿", "嘶", "嗯哼", "好的", "呃嗯"})
_STOP_VOICE_CMDS = frozenset(
    {"停止监听", "关闭监听", "停止语音", "关闭语音", "停止连续监听", "关闭连续监听", "停止连续听令", "暂停监听", "休息一下", "退出语音"}
)


def is_stop_voice_command(text: str) -> bool:
    norm = re.sub(r"[\s。！？，,.!?]+", "", text or "")
    return norm in _STOP_VOICE_CMDS


def is_filler_noise(text: str) -> bool:
    """True when continuous-mode ASR only caught a cough/hum/1-char non-command filler."""
    norm = re.sub(r"[\s。！？，,.!?]+", "", text or "")
    if not norm:
        return True
    if norm in _FILLER_NOISE:
        return True
    if len(norm) == 1 and norm not in {"点", "滚", "停"}:
        return True
    return False


def default_model_dir() -> Path:
    root = sensevoice_model_dir()
    if not any(os.getenv(k) for k in ("FREEFALL_ASR_MODEL_DIR", "FREEFALL_MODEL_DIR",
                                      "FREEFALL_LOCAL_DATA_DIR")):
        files = find_sensevoice_files()
        if files:
            return files[0].parent
    return root


def find_sensevoice_files(model_dir: Path | None = None) -> tuple[Path, Path] | None:
    """Locate `(model.int8.onnx, tokens.txt)` if present."""
    if model_dir is None:
        return (find_sensevoice_files(sensevoice_model_dir())
                or find_sensevoice_files(legacy_sensevoice_model_dir()))
    root = Path(model_dir)
    if not root.is_dir():
        return None
    model = root / "model.int8.onnx"
    if not model.is_file():
        model = root / "model.onnx"
    tokens = root / "tokens.txt"
    if model.is_file() and tokens.is_file():
        return model, tokens
    return None


def clean_transcript(text: str) -> str:
    """Strip SenseVoice metadata tags and tidy surrounding whitespace/trailing punctuation."""
    s = _SPECIAL_TAG_RE.sub("", text or "")
    s = re.sub(r"\s+", " ", s).strip()
    return s


InterimCallback = Callable[[str, bool, float], None]
FastCommandMatcher = Callable[[str], bool]


@dataclass(frozen=True)
class VoiceMetrics:
    cold_start_ms: float = 0.0
    speech_ms: float = 0.0
    tail_wait_ms: float = 0.0
    asr_ms: float = 0.0
    total_ms: float = 0.0
    early_stopped: bool = False
    threads: int = 0


def get_default_asr_threads() -> int:
    try:
        override = int(os.getenv("FREEFALL_ASR_THREADS", "0"))
    except ValueError:
        override = 0
    return override if override > 0 else min(12, max(4, os.cpu_count() or 8))


def normalize_utterance(samples: np.ndarray, *, noise_floor: float = 0.005,
                        target_peak: float = 0.85, ceiling_peak: float = 0.75,
                        max_gain: float = 12.0) -> np.ndarray:
    import numpy as np

    clean = np.nan_to_num(samples, nan=0.0, posinf=0.0, neginf=0.0)
    x = clean.astype(np.float32, copy=False)
    if not x.size:
        return x
    x -= float(np.mean(clean))
    peak = float(np.max(np.abs(x)))
    if peak <= noise_floor:
        return x
    if peak < ceiling_peak:
        x *= min(target_peak / peak, max_gain)
    return np.clip(x, -1.0, 1.0)


def _rms(frame: np.ndarray) -> float:
    return float((frame @ frame / frame.size) ** 0.5) if frame.size else 0.0


def _threshold(noise_floor: float) -> float:
    return min(0.045, max(0.0055, noise_floor * 2.6 + 0.0025))


def speech_band_ratio(frame: np.ndarray, sample_rate: int = SAMPLE_RATE) -> float:
    import numpy as np

    if not frame.size:
        return 0.0
    power = np.abs(np.fft.rfft(frame)) ** 2
    total = power.sum()
    lo = (300 * frame.size + sample_rate - 1) // sample_rate
    hi = 3400 * frame.size // sample_rate
    return float(power[lo:hi + 1].sum() / total) if total else 0.0


def is_speech_frame(frame: np.ndarray, noise_floor: float = 0.002,
                    sample_rate: int = SAMPLE_RATE) -> bool:
    return _rms(frame) >= _threshold(noise_floor) and speech_band_ratio(frame, sample_rate) >= VAD_ONSET_BAND_RATIO


def trim_trailing_silence(audio: np.ndarray, threshold: float, keep_tail_ms: int = 80,
                          sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    """Keep up to keep_tail_ms after the last energetic 20 ms block."""
    import numpy as np

    size = max(1, sample_rate * CHUNK_MS // 1000)
    end = audio.size
    while end:
        start = (end - 1) // size * size
        if _rms(audio[start:end]) >= threshold:
            return audio[:end + max(0, keep_tail_ms) * sample_rate // 1000]
        end = start
    return audio[:0]


def _trim_silero_tail(audio: np.ndarray, silence_ms: float) -> np.ndarray:
    trim = int(max(0, silence_ms - 80) * SAMPLE_RATE / 1000)
    return audio[:max(0, audio.size - trim)]


def resolve_silero_vad_path() -> Path:
    from . import model_downloader

    return model_downloader.resolve_silero_vad_path(models_root_dir())


class SileroVadAdapter:
    """Reframe on the consumer thread. None delegates a decision to spectral VAD."""

    def __init__(self, model_path: Path | None = None):
        import numpy as np

        self._detector = None
        self._partial = np.empty(SILERO_FRAME, dtype=np.float32)
        self._used = 0
        try:
            path = model_path or resolve_silero_vad_path()
            if not path.is_file():
                raise FileNotFoundError(path)
            import sherpa_onnx as sherpa

            # The outer state machine owns the endpoint, including verb pauses.
            model = sherpa.SileroVadModelConfig(
                model=str(path), window_size=SILERO_FRAME,
                min_speech_duration=0.064, min_silence_duration=0.032,
            )
            config = sherpa.VadModelConfig(silero_vad=model, sample_rate=SAMPLE_RATE)
            self._detector = sherpa.VoiceActivityDetector(config, buffer_size_in_seconds=30)
            if not callable(self._detector.is_speech_detected):
                raise TypeError("is_speech_detected unavailable")
        except Exception as exc:
            self._fallback(exc)

    @property
    def vad_backend(self) -> VadBackend:
        return "silero" if self._detector is not None else "energy_fallback"

    def _fallback(self, exc: Exception) -> None:
        detector, self._detector = self._detector, None
        _LOG.warning("Silero VAD unavailable, using energy fallback: %s", exc)
        try:
            if hasattr(detector, "close"):
                detector.close()
        except Exception:
            _LOG.warning("Failed to close Silero VAD", exc_info=True)

    def reset(self) -> None:
        self._partial.fill(0)
        self._used = 0
        if self._detector is not None:
            try:
                self._detector.reset()
            except Exception as exc:
                self._fallback(exc)

    def frames(self, chunk: np.ndarray):
        if self._detector is None:
            # A failed inference may follow a read that already buffered the
            # beginning of the next frame. Do not drop that audio on fallback.
            if self._used:
                import numpy as np

                chunk = np.concatenate((self._partial[:self._used], chunk))
                self._used = 0
            yield chunk
            return
        while chunk.size:
            n = min(SILERO_FRAME - self._used, chunk.size)
            self._partial[self._used:self._used + n] = chunk[:n]
            self._used += n
            chunk = chunk[n:]
            if self._used == SILERO_FRAME:
                self._used = 0
                yield self._partial.copy()

    def classify(self, frame: np.ndarray, noise_floor: float = 0.002) -> bool | None:
        if self._detector is not None:
            try:
                self._detector.accept_waveform(frame)
                return bool(self._detector.is_speech_detected())
            except Exception as exc:
                self._fallback(exc)
                return is_speech_frame(frame, noise_floor)
        return None


class _PreRoll:
    """Sample-counted history. Only the consumer allocates snapshots."""

    def __init__(self, capacity: int = PRE_ROLL_SAMPLES):
        import numpy as np

        self.lock = threading.RLock()
        self._data = np.empty(capacity, dtype=np.float32)
        self._end = self._size = 0
        self.total_samples = self.consumed_until = 0

    def consume(self):
        with self.lock:
            self.consumed_until = self.total_samples

    def clear(self):
        with self.lock:
            self._end = self._size = 0
            self.consumed_until = self.total_samples

    def append(self, frame):
        with self.lock:
            self._append_locked(frame)

    def _append_locked(self, frame):
        self.total_samples += frame.size
        capacity = self._data.size
        frame = frame[-capacity:]
        first = min(frame.size, capacity - self._end)
        self._data[self._end:self._end + first] = frame[:first]
        if first < frame.size:
            self._data[:frame.size - first] = frame[first:]
        self._end = (self._end + frame.size) % capacity
        self._size = min(capacity, self._size + frame.size)

    def snapshot(self) -> np.ndarray:
        import numpy as np

        with self.lock:
            count = min(self.total_samples - self.consumed_until, self._size, PRE_ROLL_SAMPLES)
            start = self._end - count
            if start >= 0:
                return self._data[start:self._end].copy()
            return np.concatenate((self._data[start:], self._data[:self._end]))


def list_input_devices() -> list[dict]:
    try:
        import sounddevice as sd

        default = sd.default.device[0]
        hosts = sd.query_hostapis()
        return [
            dict(id=i, name=d["name"], sample_rate=int(d["default_samplerate"]),
                 channels=int(d["max_input_channels"]), is_default=i == default,
                 hostapi=hosts[d["hostapi"]]["name"])
            for i, d in enumerate(sd.query_devices()) if d["max_input_channels"] > 0
        ]
    except Exception:
        _LOG.warning("Cannot enumerate input devices", exc_info=True)
        return []


class WarmMicStream:
    """One PortAudio producer, one recording consumer. No I/O in the callback."""

    def __init__(self, sample_rate: int = SAMPLE_RATE, chunk_ms: int = CHUNK_MS,
                 pre_roll_ms: int = 288, device: str | int | None = None):
        import numpy as np

        self.sample_rate = sample_rate
        self.chunk_ms = chunk_ms
        self.device = device
        self._stream = None
        self._lifecycle = threading.RLock()
        self._data_event = threading.Event()
        self._pre = _PreRoll(max(1, sample_rate * pre_roll_ms // 1000))
        self._block = sample_rate * chunk_ms // 1000
        self.device_name = ""
        self.active_device = None
        self.fallback_error = None
        self.generation = 0
        # Process the last two seconds lazily, even when the mic has been idle.
        self._noise: collections.deque = collections.deque(maxlen=max(1, 2000 // chunk_ms))
        self._backlog = 250
        slots = max(self._backlog, self._noise.maxlen)
        self._slots = np.empty((slots, self._block), dtype=np.float32)
        self._flat = self._slots.reshape(-1)
        self._lengths = np.empty(slots, dtype=np.int32)
        self._written = self._next_read = self._next_noise = 0
        self._floor = 0.002
        self._latest_rms = 0.0
        self._hangover = 0
        self._mute_until = 0.0
        self.error: str | None = None

    def _callback(self, indata, frames, time_info, status):
        now = time.monotonic()
        if not frames or now < self._mute_until:
            return
        samples = indata[:frames, 0]
        block, capacity = self._block, len(self._slots)
        count = (samples.size + block - 1) // block
        tail = samples[(count - 1) * block:]
        rms = _rms(tail)
        # Both consumers have independent cursors. Even an oversized callback
        # needs at most two contiguous writes per ring, including a short tail.
        end = self._written + count
        kept = min(count, capacity)
        start = (end - kept) % capacity
        batch = samples[(count - kept) * block:]
        first = min(batch.size, (capacity - start) * block)
        with self._pre.lock:
            if now < self._mute_until:
                return
            self._flat[start * block:start * block + first] = batch[:first]
            self._lengths[start:start + kept] = block
            if first < batch.size:
                self._flat[:batch.size - first] = batch[first:]
                self._lengths[:start + kept - capacity] = block
            self._lengths[(end - 1) % capacity] = tail.size
            self._pre._append_locked(samples)
            self._written = end
            self._next_read = max(self._next_read, end - self._backlog)
            self._next_noise = max(self._next_noise, end - self._noise.maxlen)
            self._latest_rms = rms
        self._data_event.set()

    def _copy_slot(self, index):
        slot = index % len(self._slots)
        return self._slots[slot, :self._lengths[slot]].copy()

    def start(self) -> None:
        with self._lifecycle:
            if self.is_running():
                return
            self.stop()
            self.fallback_error = None
            if not self._open() and self.device is not None:
                self.fallback_error = self.error or "input stream unavailable"
                self.device = None
                self._open()

    def _open(self) -> bool:
        try:
            import sounddevice as sd

            self._stream = sd.InputStream(
                samplerate=self.sample_rate, channels=1, dtype="float32",
                blocksize=self._block, device=self.device, callback=self._callback,
            )
            self._stream.start()
            if not self.is_running():
                raise RuntimeError("input stream inactive")
            self.active_device = getattr(self._stream, "device", self.device)
            try:
                self.device_name = sd.query_devices(self._stream.device, "input")["name"]
            except Exception:
                self.device_name = str(self.device) if self.device is not None else "系统默认"
            self.error = None
            atexit.register(self.stop)
            return True
        except Exception as exc:
            self.error = str(exc)
            _LOG.warning("Cannot start microphone %r: %s", self.device, exc)
            self.stop()
            return False

    def stop(self) -> None:
        with self._lifecycle:
            stream, self._stream = self._stream, None
            if stream is None:
                return
            self.generation += 1
            self.device_name = ""
            self.active_device = None
            atexit.unregister(self.stop)
            try:
                try:
                    stream.stop()
                finally:
                    stream.close()
            except Exception as exc:
                self.error = str(exc)
                _LOG.warning("Cannot stop microphone: %s", exc)
            finally:
                self.flush()
                self._noise.clear()
                self._floor, self._hangover = 0.002, 0
                self._data_event.set()

    def is_running(self) -> bool:
        try:
            return self._stream is not None and bool(self._stream.active)
        except Exception:
            return False

    def flush(self, mute_ms: int = 0) -> None:
        with self._pre.lock:
            if mute_ms > 0:
                self._mute_until = max(self._mute_until, time.monotonic() + mute_ms / 1000.0)
            self._next_read = self._next_noise = self._written
            self._latest_rms = 0.0
            self._pre.clear()
            self._data_event.clear()

    def latest_rms(self) -> float:
        return self._latest_rms

    def get_noise_floor(self) -> float:
        return self._floor

    def _update_noise_floor(self) -> None:
        """Run spectral analysis on the recording consumer, never on telemetry reads."""
        for _ in range(self._written - self._next_noise):
            with self._pre.lock:
                if self._next_noise >= self._written:
                    break
                frame = self._copy_slot(self._next_noise)
                self._next_noise += 1
            if is_speech_frame(frame, self._floor, self.sample_rate):
                self._hangover = 320 // self.chunk_ms + 1
            if self._hangover:
                self._hangover -= 1
                self._noise.append(None)
                continue
            self._noise.append(_rms(frame))
            levels = sorted(v for v in self._noise if v is not None)
            if not levels:
                continue
            floor = levels[(len(levels) - 1) // 5]
            self._floor = min(0.035, max(0.002, 0.9 * self._floor + 0.1 * floor))

    def get_pre_roll(self) -> list[np.ndarray]:
        data = self._pre.snapshot()
        # Right-align full callback blocks, keeping the partial oldest block.
        return [data[max(0, end - self._block):end]
                for end in range(data.size, 0, -self._block)][::-1]

    def _begin_utterance(self, replay_pre_roll: bool = True) -> list[np.ndarray]:
        # Discard backlog atomically; continuous re-arm disables pre-roll replay to prevent echo self-triggering.
        self._update_noise_floor()
        with self._pre.lock:
            snap = self.get_pre_roll() if replay_pre_roll else []
            self._next_read = self._written
            self._pre.consume()
            self._data_event.clear()
            return snap

    def read_chunk(self, timeout_s: float = 0.05) -> np.ndarray | None:
        with self._pre.lock:
            wait = self._next_read == self._written
            if wait:
                self._data_event.clear()
        if wait:
            self._data_event.wait(timeout_s)
        with self._pre.lock:
            chunk = None
            if self._next_read < self._written:
                chunk = self._copy_slot(self._next_read)
                self._next_read += 1
        self._update_noise_floor()
        return chunk


@dataclass(frozen=True)
class VoiceResult:
    ok: bool
    text: str = ""
    engine: str = ""
    audio_sec: float = 0.0
    infer_sec: float = 0.0
    error: str | None = None
    metrics: VoiceMetrics | None = None


class LocalVoiceEngine:
    """Warm, thread-safe local Chinese/English voice recognition engine."""

    def __init__(self, model_dir: Path | None = None, *, config: Config | None = None) -> None:
        self.model_dir = model_dir or default_model_dir()
        self._config = config
        self._vad: SileroVadAdapter | None = None
        self._vad_backend: VadBackend = "energy_fallback"
        self._level = (0.0, False)
        self._monitor_level = None
        self._preview_owner: threading.Event | None = None
        self._recording_mic: WarmMicStream | None = None
        self._switch_lock = threading.Lock()
        self._last_switch_error: str | None = None
        self._lock = threading.Lock()
        self._utterance_seq = 0
        self._stt_router: STTEngineRouter | None = None
        self._threads = 0
        self._mic_lock = threading.Lock()
        self.warm_stream: WarmMicStream | None = None
        self.last_metrics: VoiceMetrics | None = None
        self._recognizer = None
        self._recognizer_language = None
        self._load_error: str | None = None
        self._stop_event = threading.Event()
        self._listening = False

    @property
    def config(self) -> Config:
        if self._config is None:
            from .config import load_config

            self._config = load_config()
        return self._config

    @property
    def vad_backend(self) -> VadBackend:
        return self._vad_backend

    list_input_devices = staticmethod(list_input_devices)

    def monitor_input(self, stop: threading.Event) -> None:
        """Run a separate VAD on new history while settings are open, without consuming ASR audio."""
        try:
            self.ensure_warm_mic(cancelled=stop.is_set, preview=stop)
            if not stop.is_set():
                self._monitor_idle(stop)
        finally:
            with self._mic_lock:
                if self._monitor_level and self._monitor_level[0] is stop:
                    self._monitor_level = None
                # A normal warm-up or F8 may have taken ownership during preview.
                if self._preview_owner is stop and self.warm_stream is not None:
                    self.warm_stream.stop()
                    self.warm_stream = self._preview_owner = None

    def _monitor_idle(self, stop: threading.Event) -> None:
        vad = SileroVadAdapter()
        source = None
        cursor = 0
        while not stop.wait(0.08):
            mic = self.warm_stream
            if self._listening or mic is None or not mic.is_running():
                source = None
                continue
            if source != (mic, mic.generation):
                source = (mic, mic.generation)
                vad.reset()
                cursor = 0
            with mic._pre.lock:
                end = mic._pre.total_samples
                samples = mic._pre.snapshot() if end > cursor else None
            active = False
            if samples is not None:
                for frame in vad.frames(samples[-(end - cursor):]):
                    decision = vad.classify(frame)
                    active |= is_speech_frame(frame, mic.get_noise_floor()) if decision is None else decision
            cursor = end
            if not stop.is_set():
                self._monitor_level = (stop, source, active, vad.vad_backend)

    def get_audio_telemetry(self) -> dict:
        mic = self._recording_mic or self.warm_stream
        if isinstance(mic, WarmMicStream) and mic._stream is None:
            mic = self.warm_stream
        rms, active = self._level
        backend = self.vad_backend
        if not self._listening:
            rms, active = mic.latest_rms() if mic else 0.0, False
            level = self._monitor_level
            if level and not level[0].is_set() and mic and level[1] == (mic, mic.generation):
                active, backend = level[2:]
        stt = (self._stt_router.get_status() if self._stt_router else
               dict(stt_engine=getattr(self._config, "stt_engine", "local_fast"), stt_last_fallback=None))
        return dict(rms=rms, vad_active=active, vad_backend=backend, **stt,
                    noise_floor=mic.get_noise_floor() if mic else 0.002,
                    active_device=getattr(mic, "active_device", None),
                    last_switch_error=self._last_switch_error,
                    device_name=getattr(mic, "device_name", ""),
                    sample_rate=getattr(mic, "sample_rate", SAMPLE_RATE), channels=1)

    def switch_input_device(self, device: str | int | None) -> bool:
        """Confirm the requested stream before committing the device preference."""
        if device is not None and type(device) not in (int, str):
            self._last_switch_error = "Invalid microphone device"
            return False
        if not self._switch_lock.acquire(blocking=False):
            self._last_switch_error = "Microphone switch in progress"
            return False
        try:
            with self._mic_lock:
                config = self.config
                mic = self.warm_stream
                recording = self._recording_mic
                if recording is not mic and isinstance(recording, WarmMicStream):
                    recording.stop()
                if mic is None:
                    mic = self.warm_stream = WarmMicStream()
                else:
                    mic.stop()
                mic.device = device
                mic.start()
                if not mic.is_running() or mic.device != device:
                    reason = mic.fallback_error or mic.error or "input stream inactive"
                    self._last_switch_error = f"{device!r}: {reason}"
                    if mic.fallback_error and mic.error:
                        self._last_switch_error += f" (default: {mic.error})"
                    return False
                config.mic_device = device
                self._last_switch_error = None
                return True
        except Exception as exc:
            self._last_switch_error = str(exc) or type(exc).__name__
            _LOG.warning("Microphone switch failed", exc_info=True)
            return False
        finally:
            self._switch_lock.release()

    def ensure_warm_mic(self, *, cancelled: Callable[[], bool] | None = None,
                        preview: threading.Event | None = None) -> WarmMicStream | None:
        with self._mic_lock:
            if cancelled and cancelled():
                return None
            if self.warm_stream is None:
                self.warm_stream = WarmMicStream(device=self.config.mic_device)
                self._preview_owner = preview
            elif self._preview_owner is not None:
                self._preview_owner = preview
            self.warm_stream.start()
            return self.warm_stream if self.warm_stream.is_running() else None

    def stop_warm_mic(self) -> None:
        with self._mic_lock:
            if self.warm_stream is not None:
                self.warm_stream.stop()
                self.warm_stream = None
                self._preview_owner = None
        self._close_stt()

    def flush_warm_mic(self, mute_ms: int = 0) -> None:
        # flush() uses the history lock. UI callers needn't wait for PortAudio to open.
        mic = self.warm_stream
        if mic is not None:
            mic.flush(mute_ms=mute_ms)

    @property
    def is_listening(self) -> bool:
        return self._listening

    def stop_listening(self) -> None:
        """Stop an active recording immediately (will still transcribe speech captured so far)."""
        self._stop_event.set()
        if not self._listening:
            self._close_stt()

    def _close_stt(self) -> None:
        if self._stt_router is not None:
            self._stt_router.close()

    def backend_name(self) -> str:
        if find_sensevoice_files(self.model_dir) is not None:
            try:
                import sherpa_onnx  # noqa: F401
                import sounddevice  # noqa: F401

                return "sensevoice-local"
            except Exception:
                pass
        if sys.platform == "win32":
            return "windows-sapi"
        return "unavailable"

    def warm_up(self) -> bool:
        """Load the SenseVoice ONNX recognizer into RAM once so recognition takes ~0.12s."""
        try:
            return self._get_recognizer() is not None
        except Exception:
            return False

    def _get_recognizer(self):
        with self._lock:
            language = self.config.asr_language
            if self._recognizer is not None and self._recognizer_language in (None, language):
                return self._recognizer
            files = find_sensevoice_files(self.model_dir)
            if files is None:
                self._load_error = f"未找到本地语音模型 ({self.model_dir})"
                return None
            model_path, tokens_path = files
            try:
                import sherpa_onnx

                threads = self._threads = get_default_asr_threads()
                self._recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                    model=str(model_path),
                    tokens=str(tokens_path),
                    num_threads=threads,
                    sample_rate=SAMPLE_RATE,
                    language=language,
                    use_itn=True,
                    provider="cpu",
                )
                self._recognizer_language = language
                self._load_error = None
                return self._recognizer
            except Exception as exc:
                self._load_error = str(exc)
                return None

    def _get_stt_router(self) -> STTEngineRouter:
        with self._lock:
            if self._stt_router is None:
                from .stt_engine import LocalFastSTTEngine, STTEngineRouter

                self._stt_router = STTEngineRouter(self.config, LocalFastSTTEngine(self._get_recognizer))
            return self._stt_router

    def switch_stt_engine(self, config: Config) -> None:
        self._get_stt_router().switch_engine(config.stt_engine, config=config)

    def transcribe_samples(self, samples, *, preview: bool = False) -> VoiceResult:
        """Transcribe a 1D float32 numpy array sampled at 16 kHz."""
        import numpy as np

        arr = np.asarray(samples, dtype=np.float32).reshape(-1)
        if arr.size < SAMPLE_RATE * 80 // 1000:
            return VoiceResult(ok=False, engine="sensevoice-local", audio_sec=round(arr.size / SAMPLE_RATE, 2), error="未检测到有效人声")
        router = self._get_stt_router()
        decoder = router.local_fast if preview else router
        result = decoder.transcribe(arr, SAMPLE_RATE, language=self.config.asr_language)
        engine = "sensevoice-local" if result.engine == "local_fast" else result.engine
        text = clean_transcript(result.text)
        infer_s = round(result.latency_ms / 1000, 3)
        audio_s = round(arr.size / SAMPLE_RATE, 2)
        if not text:
            error = self._load_error if result.engine == "local_fast" else None
            return VoiceResult(ok=False, engine=engine, audio_sec=audio_s, infer_sec=infer_s,
                               error=error or "未听清语音内容，请再说一次")
        return VoiceResult(ok=True, text=text, engine=engine, audio_sec=audio_s, infer_sec=infer_s)

    def listen_once(
        self,
        *,
        initial_silence_s: float = 6.5,
        end_silence_s: float = DEFAULT_END_SILENCE_S,
        early_stop_silence_s: float = DEFAULT_EARLY_STOP_SILENCE_S,
        pending_verb_end_silence_s: float = PENDING_VERB_END_SILENCE_S,
        max_record_s: float = 14.0,
        on_level: Callable[[float, bool], None] | None = None,
        on_speech_start: Callable[[], None] | None = None,
        on_interim: InterimCallback | None = None,
        fast_command_matcher: FastCommandMatcher | None = None,
        warm_stream: WarmMicStream | None = None,
        replay_pre_roll: bool = True,
        metrics_out: dict[str, Any] | None = None,
    ) -> VoiceResult:
        started = time.perf_counter()
        with self._lock:
            self._utterance_seq += 1
            utterance_seq = self._utterance_seq
            self._stop_event.clear()
            self._listening = True
        stats = {}

        def notify(text: str, final: bool, elapsed: float) -> None:
            if on_interim and utterance_seq == self._utterance_seq:
                try:
                    on_interim(text, final, elapsed)
                except Exception:
                    pass  # A UI callback must not stop recording.

        try:
            if self.config.stt_engine != "local_fast" or self._get_recognizer() is not None:
                result = self._listen_sensevoice(
                    initial_silence_s=initial_silence_s, end_silence_s=end_silence_s,
                    early_stop_silence_s=early_stop_silence_s, max_record_s=max_record_s,
                    pending_verb_end_silence_s=pending_verb_end_silence_s,
                    on_level=on_level, notify=notify, utterance_seq=utterance_seq, matcher=fast_command_matcher,
                    speculate=on_interim is not None or fast_command_matcher is not None,
                    warm_stream=warm_stream, replay_pre_roll=replay_pre_roll, stats=stats,
                    on_speech_start=on_speech_start,
                )
            elif sys.platform == "win32":
                result = self._listen_sapi(initial_silence_s=initial_silence_s, end_silence_s=end_silence_s)
            else:
                result = VoiceResult(ok=False, engine="unavailable", error=self._load_error or "本地语音识别不可用")
            if utterance_seq != self._utterance_seq:
                return VoiceResult(ok=False, engine=result.engine, error="录音已被替换")
            metrics = VoiceMetrics(
                **stats, total_ms=(time.perf_counter() - started) * 1000,
                asr_ms=result.infer_sec * 1000, threads=self._threads,
            )
            self.last_metrics = metrics
            if metrics_out is not None:
                metrics_out.update(asdict(metrics))
            if result.ok:
                notify(result.text, True, metrics.total_ms)
            return replace(result, metrics=metrics)
        finally:
            with self._lock:
                if utterance_seq == self._utterance_seq:
                    self._listening = False
                    self._recording_mic = None
                    self._level = (0.0, False)
            if utterance_seq == self._utterance_seq and self._stop_event.is_set():
                self._close_stt()

    def _listen_sensevoice(
        self, *, initial_silence_s: float, end_silence_s: float,
        early_stop_silence_s: float, pending_verb_end_silence_s: float, max_record_s: float,
        on_level: Callable[[float, bool], None] | None, notify: InterimCallback,
        matcher: FastCommandMatcher | None, speculate: bool,
        warm_stream: WarmMicStream | None, replay_pre_roll: bool, stats: dict[str, Any], utterance_seq: int | None = None,
        on_speech_start: Callable[[], None] | None = None,
    ) -> VoiceResult:
        import numpy as np
        from .instant import (
            _clean, defer_preview, is_complete_fast_command,
            is_short_pending_guide_target, split_chinese_chain,
        )

        if utterance_seq is None:
            utterance_seq = self._utterance_seq

        def failure(message: str) -> VoiceResult:
            return VoiceResult(ok=False, engine="sensevoice-local", error=message)

        owned = warm_stream is None or not warm_stream.is_running()
        mic = WarmMicStream(device=self.config.mic_device) if owned else warm_stream
        self._recording_mic = mic
        with self._lock:
            vad, self._vad = self._vad, None
        if vad is None:
            vad = SileroVadAdapter()
        else:
            vad.reset()
        self._vad_backend = vad.vad_backend
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="voice-preview") if speculate else None
        future = candidate = None
        tail_ms = silence = voiced_ms = speech_ms = elapsed_ms = 0
        speech_version = last_preview_voice_ms = 0
        last_pause_preview_voice_ms = submitted_rev = -1
        preview_seq = last_applied_seq = submitted_seq = 0
        pending_verb_active = False
        early_stop_text = base_crossing_t = None
        preview_start = 0.0
        frames = []
        # Consumer history stops at the onset, even when the producer is ahead.
        history = _PreRoll()
        attack = []
        ready = collections.deque()
        generation = None
        threshold = _threshold(0.002)

        def collected_audio():
            audio = np.concatenate(frames)
            if silero_speech:
                # Energy trimming could remove quiet speech identified by Silero.
                return _trim_silero_tail(audio, silence)
            # The sample-accurate prefix may not be a multiple of a 20 ms block.
            offset = frames[0].size
            return audio[:offset + trim_trailing_silence(audio[offset:], threshold).size]

        def preview_samples(audio):
            # Never upload partial utterances or queue a second slow decode.
            if self.config.stt_engine == "local_fast":
                return self.transcribe_samples(audio)
            return self.transcribe_samples(audio, preview=True)

        silero_speech = False
        try:
            if owned:
                opening = time.perf_counter()
                with self._mic_lock:
                    mic.start()
                    generation = mic.generation
                stats["cold_start_ms"] = (time.perf_counter() - opening) * 1000
                if not mic.is_running():
                    return failure(f"麦克风录音失败：{mic.error or '无法启动'}")
            if not owned:
                generation = getattr(mic, "generation", 0)
                begin = getattr(mic, "_begin_utterance", None)
                if begin is not None:
                    replay = collections.deque(begin(replay_pre_roll=replay_pre_roll))
                else:
                    replay = collections.deque(mic.get_pre_roll() if replay_pre_roll else ())
            else:
                replay = collections.deque()
            started = time.monotonic()
            waiting = 0
            speech_start = None
            while not self._stop_event.is_set():
                if utterance_seq != self._utterance_seq:
                    return failure("录音已被替换")
                if speech_start is None:
                    if max(time.monotonic() - started, waiting / SAMPLE_RATE) >= initial_silence_s:
                        return failure("未检测到说话（请靠近麦克风重试）")
                elif time.monotonic() - speech_start >= max_record_s:
                    break

                if not ready:
                    chunk = replay.popleft() if replay else mic.read_chunk(timeout_s=0.02)
                    if chunk is None:
                        if not mic.is_running():
                            return failure("麦克风已停止")
                        continue
                    ready.extend(vad.frames(chunk))
                    if not ready:
                        continue
                if getattr(mic, "generation", 0) != generation:
                    return failure("麦克风已切换")
                frame = ready.popleft()
                frame_ms = frame.size * 1000 / SAMPLE_RATE
                rms = _rms(frame)
                if not frames:
                    noise_floor = mic.get_noise_floor()
                    threshold = _threshold(noise_floor)
                decision = vad.classify(frame, noise_floor)
                self._vad_backend = vad.vad_backend
                if decision is not None and self._vad_backend == "silero":
                    strong_voiced = voiced = decision
                    silero_speech |= decision
                elif not frames:
                    strong_voiced = (decision if decision is not None else
                                     rms >= threshold and speech_band_ratio(frame) >= VAD_ONSET_BAND_RATIO)
                    voiced = strong_voiced
                else:
                    band_ratio = speech_band_ratio(frame) if rms >= min(sustain_rms, locked_onset_rms) else 0.0
                    strong_voiced = rms >= locked_onset_rms and band_ratio >= VAD_ONSET_BAND_RATIO
                    weak_voiced = rms >= sustain_rms and band_ratio >= VAD_SUSTAIN_BAND_RATIO
                    if strong_voiced:
                        voiced = True
                        weak_budget_ms = VAD_WEAK_HANGOVER_MS
                    elif weak_voiced and weak_budget_ms > 0:
                        voiced = True
                        weak_budget_ms = max(0, weak_budget_ms - frame_ms)
                    else:
                        voiced = False
                self._level = (rms, voiced)
                if on_level:
                    try:
                        on_level(min(1.0, rms / max(0.025, threshold * 3)), bool(frames) or voiced)
                    except Exception:
                        pass
                if not frames:
                    waiting += frame.size
                    if not voiced:
                        for previous in attack:
                            history.append(previous)
                        attack.clear()
                        history.append(frame)
                        continue
                    attack.append(frame)
                    if self._vad_backend != "silero" and len(attack) < 3:
                        continue
                    speech_start = time.monotonic()
                    frames.append(history.snapshot())
                    frames.extend(attack)
                    history.clear()
                    # This transition happens once per utterance. Only submit work here.
                    if on_speech_start and utterance_seq == self._utterance_seq and not self._stop_event.is_set():
                        try:
                            on_speech_start()
                        except Exception:
                            logging.getLogger(__name__).debug("Speech start callback failed", exc_info=True)
                    locked_noise_floor = noise_floor
                    locked_onset_rms = threshold
                    sustain_rms = max(locked_noise_floor * VAD_SUSTAIN_FLOOR_MULT,
                                      locked_onset_rms * VAD_SUSTAIN_RMS_FACTOR)
                    weak_budget_ms = VAD_WEAK_HANGOVER_MS
                    # The common voiced branch counts the final attack frame.
                    elapsed_ms = voiced_ms = sum(f.size for f in attack[:-1]) * 1000 / SAMPLE_RATE
                else:
                    frames.append(frame)
                elapsed_ms += frame_ms
                if voiced:
                    speech_ms = elapsed_ms
                    silence = 0
                else:
                    silence += frame_ms
                # Keep weak frames for decoding without moving the fast/pending endpoint.
                tail_ms = 0 if strong_voiced else tail_ms + frame_ms
                if strong_voiced:
                    speech_version += 1
                    voiced_ms += frame_ms
                    early_stop_text = base_crossing_t = None
                    candidate = None
                stats.update(speech_ms=speech_ms, tail_wait_ms=silence)

                if future is not None and future.done():
                    try:
                        preview = future.result()
                    except Exception:
                        preview = None
                    future = None
                    if (utterance_seq == self._utterance_seq and submitted_rev == speech_version
                            and submitted_seq > last_applied_seq):
                        last_applied_seq = submitted_seq
                        if preview and preview.ok:
                            # A blind click may end recording early but must stay final-only.
                            deferred = defer_preview(preview.text)
                            complete = is_complete_fast_command(preview.text)
                            tail = (split_chinese_chain(preview.text) or [preview.text])[-1]
                            short_target = bool(re.fullmatch(
                                r"(?:单击|点击|打开|关闭|双击|右击|右键|进入|启动|选中|点一下)\s*[\u3400-\u9fff]",
                                _clean(tail))) or is_short_pending_guide_target(tail)
                            if short_target or (deferred and not complete):
                                pending_verb_active = True
                                candidate = early_stop_text = None
                            else:
                                if not deferred:
                                    notify(preview.text, False, (time.perf_counter() - preview_start) * 1000)
                                pending_verb_active = False
                                candidate = None
                                try:
                                    if complete and (not matcher or matcher(preview.text)):
                                        candidate = preview
                                        early_stop_text = preview.text
                                except Exception:
                                    pass  # A failed matcher still permits a final decode.

                if pool and future is None:
                    new_voice = voiced_ms - last_preview_voice_ms >= PREVIEW_NEW_VOICE_MS
                    pause_flush = (tail_ms >= PREVIEW_SILENCE_MS and voiced_ms > 0
                                   and last_pause_preview_voice_ms != speech_version)
                    if new_voice or (pause_flush and not (pending_verb_active and submitted_rev == speech_version)):
                        preview_start = time.perf_counter()
                        future = pool.submit(preview_samples, collected_audio())
                        preview_seq += 1
                        submitted_seq = preview_seq
                        submitted_rev = speech_version
                        last_preview_voice_ms = voiced_ms
                        if pause_flush:
                            last_pause_preview_voice_ms = speech_version

                effective_end_s = (max(end_silence_s, pending_verb_end_silence_s)
                                   if pending_verb_active else end_silence_s)
                if (candidate and early_stop_text and not pending_verb_active
                        and tail_ms >= early_stop_silence_s * 1000):
                    stats.update(early_stopped=True, tail_wait_ms=tail_ms)
                    if self.config.stt_engine == "local_fast":
                        return candidate
                    break  # Use the selected engine for the final utterance.
                # Bare 点击 gets the full 0.75 s continuation window even for short speech.
                if pending_verb_active and tail_ms >= effective_end_s * 1000:
                    stats["tail_wait_ms"] = tail_ms
                    break
                if speech_ms + silence >= max_record_s * 1000:
                    break
                if silence >= effective_end_s * 1000 and speech_ms >= 300:
                    if base_crossing_t is None:
                        base_crossing_t = time.monotonic()
                    if (not pending_verb_active and future is not None and submitted_rev == speech_version
                            and time.monotonic() - base_crossing_t < PREVIEW_INFLIGHT_GRACE_S):
                        continue
                    break
                if speech_ms < 300 and silence >= max(effective_end_s * 1000, 800):
                    break
        except Exception as exc:
            return failure(f"麦克风录音失败：{exc}")
        finally:
            if utterance_seq == self._utterance_seq:
                self._vad = vad
                if isinstance(mic, WarmMicStream) and generation == mic.generation:
                    mic._pre.consume()
            if pool:
                pool.shutdown(wait=False, cancel_futures=True)
            if owned:
                mic.stop()

        if not frames:
            return failure("已取消录音" if self._stop_event.is_set() else "未检测到有效人声")
        return self.transcribe_samples(normalize_utterance(collected_audio()))

    def _listen_sapi(self, *, initial_silence_s: float, end_silence_s: float) -> VoiceResult:
        """System.Speech uses the installed default recognizer in automatic mode."""
        t0 = time.perf_counter()
        culture = {"zh": "zh-CN", "en": "en-US"}.get(self.config.asr_language)
        argument = f" ([System.Globalization.CultureInfo]::new('{culture}'))" if culture else ""
        ps = (
            "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false);"
            "Add-Type -AssemblyName System.Speech;"
            f"$sre = New-Object System.Speech.Recognition.SpeechRecognitionEngine{argument};"
            "$sre.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar));"
            "$sre.SetInputToDefaultAudioDevice();"
            f"$sre.InitialSilenceTimeout = [TimeSpan]::FromSeconds({initial_silence_s:.1f});"
            f"$sre.EndSilenceTimeout = [TimeSpan]::FromSeconds({end_silence_s:.1f});"
            "$r = $sre.Recognize([TimeSpan]::FromSeconds(10));"
            "if ($r -and $r.Text) { [Console]::Out.Write($r.Text) };"
            "$sre.Dispose();"
        )
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=14,
                creationflags=creation_flags,
            )
            txt = clean_transcript(proc.stdout)
            if txt:
                return VoiceResult(ok=True, text=txt, engine="windows-sapi", infer_sec=round(time.perf_counter() - t0, 2))
            return VoiceResult(ok=False, engine="windows-sapi", error="未识别到语音（本地模型未就绪，已使用系统离线识别兜底）")
        except Exception as exc:
            return VoiceResult(ok=False, engine="windows-sapi", error=f"系统离线识音失败：{exc}")


_DEFAULT_ENGINE = LocalVoiceEngine()


def get_voice_engine() -> LocalVoiceEngine:
    return _DEFAULT_ENGINE


def switch_input_device(device: str | int | None) -> bool:
    return get_voice_engine().switch_input_device(device)


def get_audio_telemetry() -> dict:
    return get_voice_engine().get_audio_telemetry()


def warm_up_voice() -> bool:
    return _DEFAULT_ENGINE.warm_up()


def beep_cue(start: bool = True) -> None:
    """Subtle non-blocking audio cue so you know recording started/stopped while looking at a game."""
    if sys.platform != "win32":
        return

    def _run() -> None:
        try:
            import winsound

            winsound.Beep(880 if start else 660, 45)
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True).start()
