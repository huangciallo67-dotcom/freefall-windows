"""Local Admin-safe Chinese/English microphone voice recognition for Freefall Windows.

Why not Win+H?
On Windows 11, Win+H (`TextInputHost.exe`) runs at Medium/AppContainer integrity and is
blocked by Windows UIPI from typing into Administrator windows (which Freefall needs to
click elevated PC games/launchers like Hypergryph / Arknights). Win+H also steals focus
from games.

This module records 16 kHz mono audio directly from the default Windows microphone with
adaptive spectral VAD (plus 300ms pre-roll so the first syllable is never cut)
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

from .paths import legacy_sensevoice_model_dir, sensevoice_model_dir
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    import numpy as np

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


class WarmMicStream:
    """One PortAudio producer, one recording consumer. Lock-free audio callback."""

    def __init__(self, sample_rate: int = SAMPLE_RATE, chunk_ms: int = CHUNK_MS,
                 pre_roll_ms: int = 300, device: int | None = None):
        self.sample_rate = sample_rate
        self.chunk_ms = chunk_ms
        self.device = device
        self._stream = None
        self._lifecycle = threading.RLock()
        self._data_event = threading.Event()
        self._frames: collections.deque = collections.deque(maxlen=250)
        self._pre: collections.deque = collections.deque(maxlen=max(1, pre_roll_ms // chunk_ms))
        # Process the last two seconds lazily, even when the mic has been idle.
        self._pending: collections.deque = collections.deque(maxlen=max(1, 2000 // chunk_ms))
        self._noise: collections.deque = collections.deque(maxlen=self._pending.maxlen)
        self._floor = 0.002
        self._hangover = 0
        self._mute_until = 0.0
        self.error: str | None = None

    def _callback(self, indata, frames, time_info, status):
        if time.monotonic() < self._mute_until:
            return
        frame = indata[:, 0].copy()
        # CPython deque.append() is atomic and lock-free — zero mutex contention in PortAudio thread.
        self._frames.append(frame)
        self._pre.append(frame)
        self._pending.append(frame)
        self._data_event.set()

    def start(self) -> None:
        with self._lifecycle:
            if self.is_running():
                return
            self.stop()
            try:
                import sounddevice as sd

                self._stream = sd.InputStream(
                    samplerate=self.sample_rate, channels=1, dtype="float32",
                    blocksize=self.sample_rate * self.chunk_ms // 1000,
                    device=self.device, callback=self._callback,
                )
                self._stream.start()
                self.error = None
                atexit.register(self.stop)
            except Exception as exc:
                self.error = str(exc)
                self.stop()

    def stop(self) -> None:
        with self._lifecycle:
            stream, self._stream = self._stream, None
            if stream is None:
                return
            atexit.unregister(self.stop)
            try:
                try:
                    stream.stop()
                finally:
                    stream.close()
            except Exception as exc:
                self.error = str(exc)
            finally:
                self.flush()
                self._data_event.set()

    def is_running(self) -> bool:
        try:
            return self._stream is not None and bool(self._stream.active)
        except Exception:
            return False

    def flush(self, mute_ms: int = 0) -> None:
        if mute_ms > 0:
            self._mute_until = max(self._mute_until, time.monotonic() + mute_ms / 1000.0)
        self._frames.clear()
        self._pre.clear()
        self._pending.clear()
        self._data_event.clear()

    def get_noise_floor(self) -> float:
        pending = []
        while True:
            try:
                pending.append(self._pending.popleft())
            except IndexError:
                break
        for frame in pending:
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
        return self._floor

    def get_pre_roll(self) -> list[np.ndarray]:
        return list(self._pre)

    def _begin_utterance(self, replay_pre_roll: bool = True) -> list[np.ndarray]:
        # Discard backlog atomically; continuous re-arm disables pre-roll replay to prevent echo self-triggering.
        if not replay_pre_roll:
            self._frames.clear()
            self._pre.clear()
            self._data_event.clear()
            return []
        snap = list(self._pre)
        self._frames.clear()
        self._data_event.clear()
        return snap

    def read_chunk(self, timeout_s: float = 0.05) -> np.ndarray | None:
        try:
            return self._frames.popleft()
        except IndexError:
            pass
        self._data_event.clear()
        try:
            return self._frames.popleft()
        except IndexError:
            pass
        self._data_event.wait(timeout_s)
        try:
            return self._frames.popleft()
        except IndexError:
            return None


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

    def __init__(self, model_dir: Path | None = None) -> None:
        self.model_dir = model_dir or default_model_dir()
        self._lock = threading.Lock()
        self._utterance_seq = 0
        self._infer_lock = threading.Lock()
        self._threads = 0
        self._mic_lock = threading.Lock()
        self.warm_stream: WarmMicStream | None = None
        self.last_metrics: VoiceMetrics | None = None
        self._recognizer = None
        self._load_error: str | None = None
        self._stop_event = threading.Event()
        self._listening = False

    def ensure_warm_mic(self) -> WarmMicStream | None:
        with self._mic_lock:
            if self.warm_stream is None:
                self.warm_stream = WarmMicStream()
            self.warm_stream.start()
            return self.warm_stream if self.warm_stream.is_running() else None

    def stop_warm_mic(self) -> None:
        with self._mic_lock:
            if self.warm_stream is not None:
                self.warm_stream.stop()
                self.warm_stream = None

    def flush_warm_mic(self, mute_ms: int = 0) -> None:
        with self._mic_lock:
            if self.warm_stream is not None:
                self.warm_stream.flush(mute_ms=mute_ms)

    @property
    def is_listening(self) -> bool:
        return self._listening

    def stop_listening(self) -> None:
        """Stop an active recording immediately (will still transcribe speech captured so far)."""
        self._stop_event.set()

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
        if self._recognizer is not None:
            return self._recognizer
        with self._lock:
            if self._recognizer is not None:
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
                    language="auto",
                    use_itn=True,
                    provider="cpu",
                )
                self._load_error = None
                return self._recognizer
            except Exception as exc:
                self._load_error = str(exc)
                return None

    def transcribe_samples(self, samples) -> VoiceResult:
        """Transcribe a 1D float32 numpy array sampled at 16 kHz."""
        import numpy as np

        arr = np.asarray(samples, dtype=np.float32).reshape(-1)
        if arr.size < SAMPLE_RATE * 80 // 1000:
            return VoiceResult(ok=False, engine="sensevoice-local", audio_sec=round(arr.size / SAMPLE_RATE, 2), error="未检测到有效人声")
        rec = self._get_recognizer()
        if rec is None:
            return VoiceResult(ok=False, engine="sensevoice-local", error=self._load_error or "本地语音模型未就绪")
        # Gentle peak normalization for quiet laptop mics (never amplify pure silence)
        peak = float(np.max(np.abs(arr)))
        if 0.004 < peak < 0.35:
            arr = np.clip(arr * (0.65 / peak), -0.98, 0.98)
        t0 = time.perf_counter()
        with self._infer_lock:
            stream = rec.create_stream()
            stream.accept_waveform(SAMPLE_RATE, arr)
            rec.decode_stream(stream)
            text = clean_transcript(getattr(stream.result, "text", ""))
        infer_s = round(time.perf_counter() - t0, 3)
        audio_s = round(arr.size / SAMPLE_RATE, 2)
        if not text:
            return VoiceResult(ok=False, engine="sensevoice-local", audio_sec=audio_s, infer_sec=infer_s, error="未听清语音内容，请再说一次")
        return VoiceResult(ok=True, text=text, engine="sensevoice-local", audio_sec=audio_s, infer_sec=infer_s)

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
            if self._get_recognizer() is not None:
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
        mic = WarmMicStream() if owned else warm_stream
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="voice-preview") if speculate else None
        future = candidate = None
        tail_ms = silence = streak = last_voice = voiced_ms = 0
        speech_version = last_preview_voice_ms = 0
        last_pause_preview_voice_ms = submitted_rev = -1
        preview_seq = last_applied_seq = submitted_seq = 0
        pending_verb_active = False
        early_stop_text = base_crossing_t = None
        preview_start = 0.0
        frames = []
        # Reserve the full pre-roll *before* the three attack frames.
        history = collections.deque(maxlen=300 // CHUNK_MS + 3)
        threshold = _threshold(0.002)
        try:
            if owned:
                opening = time.perf_counter()
                mic.start()
                stats["cold_start_ms"] = (time.perf_counter() - opening) * 1000
                if not mic.is_running():
                    return failure(f"麦克风录音失败：{mic.error or '无法启动'}")
            if not owned:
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
                    if max(time.monotonic() - started, waiting * CHUNK_MS / 1000) >= initial_silence_s:
                        return failure("未检测到说话（请靠近麦克风重试）")
                elif time.monotonic() - speech_start >= max_record_s:
                    break

                frame = replay.popleft() if replay else mic.read_chunk(timeout_s=0.02)
                if frame is None:
                    if not mic.is_running():
                        return failure("麦克风已停止")
                    continue
                rms = _rms(frame)
                if not frames:
                    noise_floor = mic.get_noise_floor()
                    threshold = _threshold(noise_floor)
                    strong_voiced = rms >= threshold and speech_band_ratio(frame) >= VAD_ONSET_BAND_RATIO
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
                        weak_budget_ms = max(0, weak_budget_ms - CHUNK_MS)
                    else:
                        voiced = False
                if on_level:
                    try:
                        on_level(min(1.0, rms / max(0.025, threshold * 3)), bool(frames) or voiced)
                    except Exception:
                        pass
                if not frames:
                    waiting += 1
                    history.append(frame)
                    streak = streak + 1 if voiced else 0
                    if streak < 3:
                        continue
                    speech_start = time.monotonic()
                    frames.extend(history)
                    # This transition happens once per utterance. Only submit work here.
                    if on_speech_start and utterance_seq == self._utterance_seq and not self._stop_event.is_set():
                        try:
                            on_speech_start()
                        except Exception:
                            logging.getLogger(__name__).debug("Speech start callback failed", exc_info=True)
                    lead = len(frames) - streak
                    locked_noise_floor = noise_floor
                    locked_onset_rms = threshold
                    sustain_rms = max(locked_noise_floor * VAD_SUSTAIN_FLOOR_MULT,
                                      locked_onset_rms * VAD_SUSTAIN_RMS_FACTOR)
                    weak_budget_ms = VAD_WEAK_HANGOVER_MS
                    # The common voiced branch counts the final attack frame.
                    voiced_ms = (streak - 1) * CHUNK_MS
                else:
                    frames.append(frame)
                if voiced:
                    last_voice = len(frames)
                    silence = 0
                else:
                    silence += CHUNK_MS
                # Keep weak frames for decoding without moving the fast/pending endpoint.
                tail_ms = 0 if strong_voiced else tail_ms + CHUNK_MS
                if strong_voiced:
                    speech_version += 1
                    voiced_ms += CHUNK_MS
                    early_stop_text = base_crossing_t = None
                    candidate = None
                speech_ms = (last_voice - lead) * CHUNK_MS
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
                        audio = trim_trailing_silence(np.concatenate(frames), threshold)
                        future = pool.submit(self.transcribe_samples, audio)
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
                    return candidate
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
            if pool:
                pool.shutdown(wait=False, cancel_futures=True)
            if owned:
                mic.stop()

        if not frames:
            return failure("已取消录音" if self._stop_event.is_set() else "未检测到有效人声")
        audio = trim_trailing_silence(np.concatenate(frames), threshold)
        return self.transcribe_samples(audio)

    def _listen_sapi(self, *, initial_silence_s: float, end_silence_s: float) -> VoiceResult:
        """Offline Windows System.Speech (zh-CN) fallback when SenseVoice model is absent."""
        t0 = time.perf_counter()
        ps = (
            "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false);"
            "Add-Type -AssemblyName System.Speech;"
            "$sre = New-Object System.Speech.Recognition.SpeechRecognitionEngine ([System.Globalization.CultureInfo]::new('zh-CN'));"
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
