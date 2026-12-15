"""Local Admin-safe Chinese/English microphone voice recognition for Freefall Windows.

Why not Win+H?
On Windows 11, Win+H (`TextInputHost.exe`) runs at Medium/AppContainer integrity and is
blocked by Windows UIPI from typing into Administrator windows (which Freefall needs to
click elevated PC games/launchers like Hypergryph / Arknights). Win+H also steals focus
from games.

This module records 16 kHz mono audio directly from the default Windows microphone with
adaptive-noise-floor energy VAD (plus 250ms pre-roll so the first syllable is never cut)
and transcribes locally in ~0.12s using `sherpa-onnx` SenseVoiceSmall (int8 ONNX,
zh/en/ja/ko/yue), with automatic offline `System.Speech` (`zh-CN`) fallback.
"""
from __future__ import annotations

import collections
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

SAMPLE_RATE = 16000
CHUNK_MS = 50
CHUNK_SAMPLES = SAMPLE_RATE * CHUNK_MS // 1000  # 800 samples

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
    env_dir = os.environ.get("FREEFALL_ASR_MODEL_DIR", "").strip().strip('"').strip("'")
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".freefall" / "models" / "sense-voice-int8"


def find_sensevoice_files(model_dir: Path | None = None) -> tuple[Path, Path] | None:
    """Locate `(model.int8.onnx, tokens.txt)` if present."""
    root = model_dir or default_model_dir()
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


@dataclass(frozen=True)
class VoiceResult:
    ok: bool
    text: str = ""
    engine: str = ""
    audio_sec: float = 0.0
    infer_sec: float = 0.0
    error: str | None = None


class LocalVoiceEngine:
    """Warm, thread-safe local Chinese/English voice recognition engine."""

    def __init__(self, model_dir: Path | None = None) -> None:
        self.model_dir = model_dir or default_model_dir()
        self._lock = threading.Lock()
        self._recognizer = None
        self._load_error: str | None = None
        self._stop_event = threading.Event()
        self._listening = False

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

                threads = max(4, min(8, (os.cpu_count() or 8) // 2 or 4))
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

        rec = self._get_recognizer()
        if rec is None:
            return VoiceResult(ok=False, engine="sensevoice-local", error=self._load_error or "本地语音模型未就绪")
        arr = np.asarray(samples, dtype=np.float32).reshape(-1)
        if arr.size < SAMPLE_RATE // 8:
            return VoiceResult(ok=False, engine="sensevoice-local", audio_sec=round(arr.size / SAMPLE_RATE, 2), error="未检测到有效人声")
        # Gentle peak normalization for quiet laptop mics (never amplify pure silence)
        peak = float(np.max(np.abs(arr)))
        if 0.004 < peak < 0.35:
            arr = np.clip(arr * (0.65 / peak), -0.98, 0.98)
        t0 = time.perf_counter()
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
        end_silence_s: float = 0.75,
        max_record_s: float = 14.0,
        on_level: Callable[[float, bool], None] | None = None,
    ) -> VoiceResult:
        """Record a single utterance from the default mic with auto-VAD and transcribe locally."""
        self._stop_event.clear()
        self._listening = True
        try:
            rec = self._get_recognizer()
            if rec is not None:
                return self._listen_sensevoice(
                    initial_silence_s=initial_silence_s,
                    end_silence_s=end_silence_s,
                    max_record_s=max_record_s,
                    on_level=on_level,
                )
            if sys.platform == "win32":
                return self._listen_sapi(initial_silence_s=initial_silence_s, end_silence_s=end_silence_s)
            return VoiceResult(ok=False, engine="unavailable", error=self._load_error or "本地语音识别不可用")
        finally:
            self._listening = False

    def _listen_sensevoice(
        self,
        *,
        initial_silence_s: float,
        end_silence_s: float,
        max_record_s: float,
        on_level: Callable[[float, bool], None] | None,
    ) -> VoiceResult:
        import numpy as np
        import sounddevice as sd

        pre_roll_chunks = 6  # 300ms pre-roll so the first Chinese syllable is never clipped
        calib_chunks = 3  # 150ms ambient noise calibration
        pre_roll: collections.deque = collections.deque(maxlen=pre_roll_chunks)
        all_chunks: list = []
        voiced_chunks: list = []

        noise_samples: list[float] = []
        threshold = 0.008
        speech_started = False
        speech_start_t = 0.0
        last_voice_t = 0.0
        t_open = time.monotonic()

        try:
            with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="float32", blocksize=CHUNK_SAMPLES) as stream:
                while True:
                    data, _overflow = stream.read(CHUNK_SAMPLES)
                    mono = np.asarray(data[:, 0], dtype=np.float32).copy()
                    rms = float(np.sqrt(np.mean(mono * mono))) if mono.size else 0.0
                    now = time.monotonic()

                    # Calibrate ambient noise floor on the first 150ms (laptop fans, AC, etc.)
                    if len(noise_samples) < calib_chunks:
                        noise_samples.append(rms)
                        pre_roll.append(mono)
                        if len(noise_samples) == calib_chunks:
                            floor = sorted(noise_samples)[len(noise_samples) // 2]
                            threshold = min(0.045, max(0.0055, floor * 2.6 + 0.003))
                        continue

                    is_voice = rms >= threshold
                    if on_level is not None:
                        level = min(1.0, rms / max(0.025, threshold * 3.0))
                        try:
                            on_level(level, speech_started or is_voice)
                        except Exception:
                            pass

                    if not speech_started:
                        pre_roll.append(mono)
                        if len(all_chunks) < int(max_record_s * 1000 / CHUNK_MS):
                            all_chunks.append(mono)
                        if is_voice:
                            speech_started = True
                            speech_start_t = now
                            last_voice_t = now
                            voiced_chunks.extend(pre_roll)
                            pre_roll.clear()
                        elif self._stop_event.is_set():
                            # User tapped F8 manually: still transcribe captured audio if any voice energy exists
                            if all_chunks:
                                candidate = np.concatenate(all_chunks)
                                if float(np.max(np.abs(candidate))) >= 0.004:
                                    return self.transcribe_samples(candidate)
                            return VoiceResult(ok=False, engine="sensevoice-local", error="已取消录音")
                        elif (now - t_open) >= initial_silence_s:
                            return VoiceResult(ok=False, engine="sensevoice-local", error="未检测到说话（请靠近麦克风重试）")
                    else:
                        voiced_chunks.append(mono)
                        if is_voice:
                            last_voice_t = now
                        if self._stop_event.is_set():
                            break
                        if (now - last_voice_t) >= end_silence_s and (now - speech_start_t) >= 0.35:
                            break
                        if (now - speech_start_t) >= max_record_s:
                            break
        except Exception as exc:
            return VoiceResult(ok=False, engine="sensevoice-local", error=f"麦克风录音失败：{exc}")

        if not voiced_chunks:
            return VoiceResult(ok=False, engine="sensevoice-local", error="未检测到有效人声")
        audio = np.concatenate(voiced_chunks)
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
