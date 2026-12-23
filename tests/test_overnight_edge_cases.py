"""Offline edge cases for the model downloader and voice/VAD helpers.

Pure mock: no network, no microphone, no model weights. The downloader cases
pin the wire behaviour measured against ModelScope on 2026-12-23: direct
files (tokens.txt) answer Range with ``200`` plus a ``Content-Range`` header
and a truncated body, an at/past-EOF range with an empty ``200``, while the
CDN-served model file answers a proper ``206`` / ``416``.
"""
import hashlib
import io
from unittest.mock import Mock

import numpy as np
import pytest

from freefall import model_downloader as dl
from freefall import voice_win as voice
from freefall.audio import sources
from freefall.audio.vad import EnergyVAD, rms_dbfs

FILES = {"model.int8.onnx": b"m" * 5000, "tokens.txt": b"t" * 3000}
HASHES = {key: hashlib.sha256(data).hexdigest() for key, data in FILES.items()}


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    for key in ("MODEL_SOURCE_URL", "MODEL_MIRROR_URL", "NO_MODEL_DOWNLOAD"):
        monkeypatch.delenv("FREEFALL_" + key, raising=False)


def response(data, status=200, headers=None):
    stream = io.BytesIO(data)
    stream.status = status
    stream.headers = {"Content-Length": str(len(data)), **(headers or {})}
    return stream


def ensure(root, handler, **kwargs):
    return dl.ensure_sensevoice_model(
        root, opener=Mock(open=handler), expected_hashes=HASHES, **kwargs)


def tail_handler(name, make):
    """Serve `make(data, range_header)` for one file, full bodies otherwise."""
    def handler(request, timeout):
        filename = request.full_url.rsplit("/", 1)[-1]
        if filename == name:
            return make(FILES[filename], request.get_header("Range"))
        return response(FILES[filename])
    return handler


# --- downloader: 200-vs-206 resume semantics -------------------------------

def test_modelscope_style_200_with_content_range_resumes_by_appending(tmp_path):
    part = tmp_path / "tokens.txt.part"
    part.write_bytes(FILES["tokens.txt"][:1000])

    def make(data, range_header):
        assert range_header == "bytes=1000-"
        return response(data[1000:], 200, {
            "Content-Range": f"bytes 1000-{len(data) - 1}/{len(data)}"})

    result = ensure(tmp_path, tail_handler("tokens.txt", make))
    assert result.ok and result.source == "modelscope"
    assert result.tokens_path.read_bytes() == FILES["tokens.txt"]


def test_200_content_range_starting_elsewhere_is_rejected_not_appended(tmp_path):
    part = tmp_path / "tokens.txt.part"
    part.write_bytes(FILES["tokens.txt"][:1000])

    def handler(request, timeout):
        filename = request.full_url.rsplit("/", 1)[-1]
        if "modelscope" in request.full_url and filename == "tokens.txt":
            # Body is the tail from 500, not from our 1000 offset: appending
            # would corrupt, restarting would lose the prefix. Must fail over.
            return response(FILES[filename][500:], 200, {
                "Content-Range": f"bytes 500-{len(FILES[filename]) - 1}/{len(FILES[filename])}"})
        return response(FILES[filename])

    result = ensure(tmp_path, handler)
    assert result.ok and result.source == "hf-mirror"
    assert result.tokens_path.read_bytes() == FILES["tokens.txt"]


def test_206_with_wrong_content_range_start_fails_over(tmp_path):
    (tmp_path / "model.int8.onnx.part").write_bytes(FILES["model.int8.onnx"][:42])

    def handler(request, timeout):
        filename = request.full_url.rsplit("/", 1)[-1]
        if "modelscope" in request.full_url and filename == "model.int8.onnx":
            return response(FILES[filename], 206, {
                "Content-Range": f"bytes 0-{len(FILES[filename]) - 1}/{len(FILES[filename])}"})
        return response(FILES[filename])

    result = ensure(tmp_path, handler)
    assert result.ok and result.source == "hf-mirror"


def test_complete_part_is_used_without_any_request_for_it(tmp_path):
    (tmp_path / "model.int8.onnx.part").write_bytes(FILES["model.int8.onnx"])
    seen = []

    def handler(request, timeout):
        seen.append(request.full_url)
        return response(FILES[request.full_url.rsplit("/", 1)[-1]])

    result = ensure(tmp_path, handler)
    assert result.ok and result.source == "modelscope"
    assert seen == [dl.resolve_model_sources()[0].url + "/tokens.txt"]


def test_oversized_stale_part_empty_200_restarts_from_scratch(tmp_path):
    (tmp_path / "tokens.txt.part").write_bytes(b"z" * 9999)
    calls = []

    def make(data, range_header):
        calls.append(range_header)
        if range_header:
            return response(b"", 200)  # ModelScope at/past-EOF answer
        return response(data)

    result = ensure(tmp_path, tail_handler("tokens.txt", make))
    assert result.ok and result.source == "modelscope"
    assert calls == ["bytes=9999-", None]
    assert result.tokens_path.read_bytes() == FILES["tokens.txt"]


def test_missing_content_length_still_verifies_and_reports_zero_percent(tmp_path):
    events = []

    def handler(request, timeout):
        data = FILES[request.full_url.rsplit("/", 1)[-1]]
        stream = io.BytesIO(data)
        stream.status = 200
        stream.headers = {}  # chunked / HEAD-like: no total known
        return stream

    result = ensure(tmp_path, handler, on_progress=events.append)
    assert result.ok
    downloading = [e for e in events if e.stage == "downloading"]
    assert downloading and all(e.total_bytes == 0 and e.percent == 0.0
                               for e in downloading)
    assert events[-1].stage == "done" and events[-1].percent == 100.0


def test_truncated_body_with_lying_content_length_fails_over(tmp_path):
    def handler(request, timeout):
        filename = request.full_url.rsplit("/", 1)[-1]
        if "modelscope" in request.full_url and filename == "model.int8.onnx":
            return response(FILES[filename][:100], 200,
                            {"Content-Length": str(len(FILES[filename]))})
        return response(FILES[filename])

    result = ensure(tmp_path, handler)
    assert result.ok and result.source == "hf-mirror"
    assert "Truncated" in (result.error or "") or result.attempts[0] == "modelscope"


def test_hash_mismatch_deletes_part_so_next_source_starts_clean(tmp_path):
    ranges = []

    def handler(request, timeout):
        filename = request.full_url.rsplit("/", 1)[-1]
        if filename == "tokens.txt":
            ranges.append(request.get_header("Range"))
            if "modelscope" in request.full_url:
                return response(b"x" * len(FILES[filename]))
        return response(FILES[filename])

    result = ensure(tmp_path, handler)
    assert result.ok and result.source == "hf-mirror"
    assert ranges == [None, None]  # corrupt .part was not resumed


def test_cancel_mid_download_removes_parts_and_stops(tmp_path):
    state = {"cancel": False}

    def handler(request, timeout):
        data = FILES[request.full_url.rsplit("/", 1)[-1]]
        stream = response(data)
        real_read = stream.read

        def read(size=-1):
            block = real_read(size)
            state["cancel"] = True
            return block

        stream.read = read
        return stream

    result = ensure(tmp_path, handler, cancelled=lambda: state["cancel"])
    assert not result.ok and result.attempts == ("modelscope",)
    assert not list(tmp_path.glob("*.part*"))


def test_symlinked_part_is_refused(tmp_path):
    target = tmp_path / "elsewhere.bin"
    target.write_bytes(b"z" * 10)
    try:
        (tmp_path / "tokens.txt.part").symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    result = ensure(tmp_path, lambda request, timeout: response(
        FILES[request.full_url.rsplit("/", 1)[-1]]))
    assert not result.ok
    assert target.read_bytes() == b"z" * 10  # never written through the link


def test_progress_percent_is_monotonic_and_bounded_on_resume(tmp_path):
    (tmp_path / "model.int8.onnx.part").write_bytes(FILES["model.int8.onnx"][:2500])
    events = []

    def make(data, range_header):
        return response(data[2500:], 206, {
            "Content-Range": f"bytes 2500-{len(data) - 1}/{len(data)}"})

    result = ensure(tmp_path, tail_handler("model.int8.onnx", make),
                    on_progress=events.append)
    assert result.ok
    percents = [e.percent for e in events
                if e.stage == "downloading" and e.filename == "model.int8.onnx"]
    assert percents == sorted(percents)
    assert all(50.0 <= p <= 100.0 for p in percents)


# --- voice helpers: empty / extreme inputs ---------------------------------

def test_normalize_empty_and_silence():
    assert voice.normalize_utterance(np.empty(0, dtype=np.float32)).size == 0
    quiet = np.full(1600, 0.001, dtype=np.float32)
    out = voice.normalize_utterance(quiet.copy())
    assert np.max(np.abs(out)) <= 0.001 + 1e-6  # below noise floor: no gain


def test_normalize_nan_inf_and_clipping():
    samples = np.array([np.nan, np.inf, -np.inf, 0.5, -0.5] * 400, dtype=np.float32)
    out = voice.normalize_utterance(samples)
    assert np.isfinite(out).all()
    assert np.max(np.abs(out)) <= 1.0


def test_normalize_gain_is_capped():
    samples = np.tile(np.array([0.01, -0.01], dtype=np.float32), 800)
    out = voice.normalize_utterance(samples, max_gain=12.0)
    assert np.max(np.abs(out)) <= 0.01 * 12.0 + 1e-6


def test_rms_and_speech_frame_on_empty():
    assert voice._rms(np.empty(0, dtype=np.float32)) == 0.0
    assert voice.is_speech_frame(np.empty(0, dtype=np.float32)) is False
    assert voice.speech_band_ratio(np.empty(0, dtype=np.float32)) == 0.0


def test_trim_trailing_silence_all_silence_and_no_silence():
    silence = np.zeros(16000, dtype=np.float32)
    assert voice.trim_trailing_silence(silence, 0.01).size == 0
    loud = np.full(16000, 0.5, dtype=np.float32)
    assert voice.trim_trailing_silence(loud, 0.01).size == loud.size


def test_pre_roll_wraparound_and_consume_watermark():
    ring = voice._PreRoll(capacity=8)
    ring.append(np.arange(6, dtype=np.float32))
    ring.append(np.arange(6, 12, dtype=np.float32))
    assert ring.snapshot().tolist() == [4, 5, 6, 7, 8, 9, 10, 11]
    ring.consume()
    assert ring.snapshot().size == 0
    ring.append(np.array([99], dtype=np.float32))
    assert ring.snapshot().tolist() == [99]
    ring.clear()
    assert ring.snapshot().size == 0


def test_pre_roll_oversized_frame_keeps_only_tail():
    ring = voice._PreRoll(capacity=4)
    ring.append(np.arange(10, dtype=np.float32))
    assert ring.snapshot().tolist() == [6, 7, 8, 9]


def test_silero_adapter_without_model_reframes_losslessly(tmp_path):
    adapter = voice.SileroVadAdapter(model_path=tmp_path / "missing.onnx")
    assert adapter.vad_backend == "energy_fallback"
    chunk = np.arange(100, dtype=np.float32)
    frames = list(adapter.frames(chunk))
    assert len(frames) == 1 and np.array_equal(frames[0], chunk)
    assert adapter.classify(chunk) is None  # delegates to spectral VAD


# --- EnergyVAD / sources ----------------------------------------------------

def pcm(level, ms, rate=16000):
    return (np.full(rate * ms // 1000, level, dtype=np.int16)).tobytes()


def test_energy_vad_empty_and_odd_byte_chunks_do_not_crash():
    vad = EnergyVAD()
    assert vad.feed(b"") == []
    assert vad.feed(b"\x01") == []  # half a sample
    assert rms_dbfs(b"") == -120.0
    assert rms_dbfs(b"\x00\x00" * 100) == -120.0


def test_energy_vad_start_end_and_flush():
    vad = EnergyVAD(start_ms=60, hangover_ms=100)
    kinds = []
    for _ in range(10):
        kinds += [e.kind for e in vad.feed(pcm(12000, 30))]
    assert "start" in kinds
    for _ in range(10):
        kinds += [e.kind for e in vad.feed(pcm(0, 30))]
    assert kinds[-1] == "end"
    assert vad.flush() == []  # already closed


def test_energy_vad_max_utterance_caps_buffer():
    vad = EnergyVAD(start_ms=30, hangover_ms=60000, max_utterance_s=0.3)
    ends = []
    for _ in range(50):
        ends += [e for e in vad.feed(pcm(12000, 30)) if e.kind == "end"]
        if ends:
            break
    assert ends and len(ends[0].pcm) <= int(0.3 * 16000 * 2) + 30 * 32


def test_resample_identity_and_downsample():
    data = pcm(1000, 100)
    assert sources.resample(data, 16000, 16000) == data
    half = sources.resample(data, 16000, 8000)
    assert len(half) == len(data) // 2


def test_wav_roundtrip_and_truncation_detection(tmp_path):
    path = tmp_path / "a.wav"
    sources.write_wav(path, pcm(500, 50), 16000)
    data, rate = sources.read_wav(path)
    assert rate == 16000 and len(data) == 1600
    raw = path.read_bytes()
    path.write_bytes(raw[:-100])
    with pytest.raises((ValueError, EOFError)):
        sources.read_wav(path)
