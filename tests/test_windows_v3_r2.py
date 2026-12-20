"""Offline Windows regressions. No desktop, native OCR, microphone or input."""
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image

from freefall import _win32, instant, voice_win as voice
from freefall.act.events import OSEvent
from freefall.act.windows import WindowsBackend, normalize_absolute
from freefall.capture import ocr_win as ocr
from test_v3_p0_blind_and_ocr import InlinePool, rig


@pytest.mark.parametrize("word", ["单击。", "双击！", "帮我点一下吧", " 右 键 "])
def test_final_only(word):
    assert instant.defer_preview(word) and instant.match(word, is_final=False) is None
    assert instant.is_complete_fast_command(word)
    assert not instant.is_pending_verb_prefix(word)
    assert not instant.reject_pointer_phrase(word)
    assert instant.match(word).kind == "blind_click"
    assert instant.is_pending_verb_prefix("点击")
    assert instant.match("点击", is_final=False) is None


def test_stale_voice_revision(monkeypatch):
    np = pytest.importorskip("numpy")
    monkeypatch.setattr(voice, "ThreadPoolExecutor", InlinePool)
    monkeypatch.setattr(voice, "speech_band_ratio", lambda _: 0.8)
    loud = np.full(voice.CHUNK_SAMPLES, .2, dtype="float32")
    read = Mock(side_effect=[loud] * 18 + [np.zeros_like(loud)] * 60)
    mic = SimpleNamespace(is_running=lambda: True, get_pre_roll=list,
                          get_noise_floor=lambda: .002, read_chunk=read)
    engine = voice.LocalVoiceEngine()
    engine._recognizer = object()
    decoded, seen = [], []

    def decode(audio):
        word = "打开设置" if read.call_count < 18 else "单击"
        decoded.append(word)
        return voice.VoiceResult(ok=True, text=word, engine="fake")

    engine.transcribe_samples = decode
    result = engine.listen_once(warm_stream=mic, fast_command_matcher=instant.is_complete_fast_command,
                                on_interim=lambda t, final, ms: seen.append((t, final)))
    assert decoded[0] == "打开设置" and seen == [("单击", True)]
    assert result.metrics.tail_wait_ms == 260


def test_homophones():
    pytest.importorskip("pypinyin")
    assert ocr._pinyin_keys("单机") == ocr._pinyin_keys("单击")
    for word in ("单机", "双鸡", "帮我右健吧"):
        assert instant.reject_pointer_phrase(word) and instant.match(word) is None
    assert not instant.is_pending_verb_prefix("单击")


@pytest.fixture
def frame(monkeypatch):
    monkeypatch.setattr(ocr, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ocr, "_OCR_CACHE", ocr.OCRFrameCache())
    return Image.new("RGB", (200, 100))


def test_cache_dimensions_and_release(frame, monkeypatch):
    read = Mock(return_value=[ocr.OCRBox("设置", (5, 5, 25, 25))])
    monkeypatch.setattr(ocr, "_read_region", read)
    args = dict(hwnd=10, focus_rect=(0, 0, 90, 90), dpi_scale=1, mode="a")

    def query():
        return ocr.search_text(frame, "设置", **args).match

    assert not query().cache_hit and query().cache_hit
    for key, value in (("hwnd", 11), ("focus_rect", (0, 0, 80, 80)),
                       ("dpi_scale", 1.5), ("mode", "b")):
        args[key] = value
        assert not query().cache_hit
    backend = WindowsBackend.__new__(WindowsBackend)
    backend._dispatch = Mock()
    before = ocr._OCR_CACHE.generation
    backend.post(OSEvent(kind="mouse_up", button="left", reposition=False))
    assert ocr._OCR_CACHE.generation == before + 1
    assert not query().cache_hit and read.call_count == 6


def test_roi_order(frame, monkeypatch):
    read = Mock(side_effect=[[], [ocr.OCRBox("设置", (130, 5, 150, 25))]])
    monkeypatch.setattr(ocr, "_read_region", read)
    roi = (0, 0, 80, 80)
    result = ocr.search_text(frame, "设置", focus_rect=roi)
    assert result.match.center == (140, 15)
    assert [c.args[1] for c in read.call_args_list] == [roi, (0, 0, 200, 100)]
    assert [c.args[2] for c in read.call_args_list] == ["winrt_roi", "winrt_full"]


def test_single_character(frame, monkeypatch):
    assert ocr.SINGLE_CHAR_WHITELIST == ocr.CONFIRM_SINGLE_CHAR_WHITELIST == set("是否好")
    monkeypatch.setattr(ocr, "_pinyin_keys", Mock(side_effect=AssertionError))
    for char, wrong in zip("是否好", "事缶号"):
        for text in (wrong, "这里" + char + "吗"):
            assert ocr.match_ocr_boxes(char, [ocr.OCRBox(text, (0, 0, 10, 10))]) is None
    assert ocr.search_text(frame, "关").status == "empty"


@pytest.mark.parametrize("stop", [False, True])
def test_interruptible_extra_frame(frame, monkeypatch, stop):
    cancelled = threading.Event()
    find = Mock(return_value=None)
    monkeypatch.setattr(ocr, "find_text_on_image", find)
    bounded = Mock(wraps=ocr._bounded)
    monkeypatch.setattr(ocr, "_bounded", bounded)

    def grab():
        if stop:
            cancelled.set()
        return frame

    extra = Mock(side_effect=grab)
    assert ocr.search_text(frame, "设置", recapture=extra, cancelled=cancelled.is_set).status == "empty"
    extra.assert_called_once()
    assert find.call_count == (1 if stop else 2)
    assert 0 < bounded.call_args.args[1] <= .150


def test_timeout_during_constructor(frame, monkeypatch):
    entered, resume, finished = threading.Event(), threading.Event(), threading.Event()
    fresh = object()
    monkeypatch.setattr(ocr, "_WORKER", ocr._WindowsOCRWorker())
    for name, value in (("_RAPID_FAST", None), ("_RAPID_HI", None), ("_RAPID_UNAVAILABLE", False)):
        monkeypatch.setattr(ocr, name, value)

    def construct(**kwargs):
        entered.set()
        resume.wait(2)
        return object()

    module = SimpleNamespace(RapidOCR=construct)
    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", module)

    def slow():
        try:
            return ocr._get_rapid_ocr()
        finally:
            finished.set()

    try:
        assert ocr._bounded(slow, .2).status == "timeout"
        assert entered.is_set() and not finished.is_set()
        with ocr._STATE:
            assert ocr._OCR_CACHE.generation == 1 and ocr._ACTIVE is None
        module.RapidOCR = lambda **kw: fresh
        assert ocr._bounded(ocr._get_rapid_ocr, 1) is fresh
    finally:
        resume.set()
        assert finished.wait(1)
    assert ocr._RAPID_FAST is fresh


@pytest.mark.parametrize("status", ["ambiguous", "timeout"])
def test_no_guess(rig, status):
    rig.find.return_value = ocr.OCRResult(status)
    result = rig.run()
    assert not result.ok and result.meta["status"] == status
    rig.events.post.assert_not_called()


def test_secondary_display():
    assert normalize_absolute(-1, -1, -1920, -1080, 1920, 1080) == (65535, 65535)
    assert normalize_absolute(-3000, 800, -1920, -1080, 1920, 1080) == (0, 65535)
    assert normalize_absolute(100, 100, -20, -20, 1, 0) == (0, 0)


@pytest.mark.parametrize("word", ["Esc×2", "停止监听", "休息一下"])
def test_abort(rig, word):
    result = rig.run(word)
    assert not result.ok and result.meta["cancelled"] and rig.switch.stopped
    rig.events.post.assert_not_called()
    rig.grab.assert_not_called()


def test_uipi(rig, monkeypatch):
    monkeypatch.setattr(_win32, "inspect_window_at", lambda *a: {"uipi_blocked": True})
    assert rig.run("单击").meta["uipi_blocked"]
    rig.events.post.assert_not_called()


def test_hidden_worker(monkeypatch):
    worker = ocr._WindowsOCRWorker()
    worker._script_path = Mock()
    proc = Mock()
    proc.stdout.readline.return_value = '{"ready":true}'
    popen = Mock(return_value=proc)
    monkeypatch.setattr(ocr, "_WORKER", worker)
    monkeypatch.setattr(ocr, "subprocess", SimpleNamespace(Popen=popen, PIPE=-1, DEVNULL=-3,
                                                         CREATE_NO_WINDOW=0x08000000))
    assert ocr._bounded(worker._ensure_started, 1) is proc
    assert popen.call_args.kwargs["creationflags"] == 0x08000000


def test_live_model_click_without_intent_invalidates_cache(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock
    from freefall.agents import controller
    from freefall.commands import parse_line

    monkeypatch.setattr(instant, "match", Mock(return_value=None))
    invalidate = Mock()
    monkeypatch.setattr(ocr, "invalidate_cache", invalidate)
    monkeypatch.setattr(controller, "load_config", Mock(return_value=Mock(data_dir=".")))
    for target in ("telemetry.Telemetry", "tasks.TaskStore", "providers.get_provider",
                   "decide.get_decider", "capture.backends.make_backend", "capture.capturer.Capturer",
                   "capture.ring.FrameRing", "capture.gate.ChangeGate", "safety.SafetyGate",
                   "brain.BrainConfig", "act.backend.make_input_backend"):
        monkeypatch.setattr("freefall." + target, Mock())
    monkeypatch.setattr("freefall.capture.displays.pick_display", Mock(return_value=Mock(width_pt=800, height_pt=600)))
    monitor = Mock()
    monitor.return_value.start.return_value.error = None
    monkeypatch.setattr("freefall.act.interrupt.UserInputMonitor", monitor)
    monkeypatch.setattr(controller.chatgpt, "close_all", AsyncMock())
    monkeypatch.setattr("freefall.providers._http.aclose_all", AsyncMock())
    monkeypatch.setattr("freefall.act.executor.Executor.execute", AsyncMock(return_value=SimpleNamespace(error=None)))

    def fake_brain(*, executor, **kwargs):
        async def run(task):
            await executor.execute(parse_line("click 10 20"), None)
            return SimpleNamespace(status="done")

        return SimpleNamespace(run=run)

    monkeypatch.setattr("freefall.brain.Brain", fake_brain)
    result = asyncio.run(controller.TriAgentController(config=Mock()).run_screen_task(
        "请根据当前屏幕内容选择合适的按钮", live=True, provider_spec="chatgpt:"))
    assert result.ok and result.channel == "freefall-screen", result.error
    invalidate.assert_called_once_with(reason="post_click")
