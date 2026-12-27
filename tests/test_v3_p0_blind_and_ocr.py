"""Offline P0 contracts. No desktop, microphone or OCR runtime required."""
import os
import sys
from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from PIL import Image

from freefall import _win32 as win, instant, voice_win as voice
from freefall.act import backend
from freefall.act.executor import Executor
from freefall.act.windows import normalize_absolute
from freefall.agents import controller as ctrl
from freefall.capture import backends, displays, ocr_win as ocr
from freefall.config import Config
from freefall.safety import KillSwitch
from freefall.types import DisplayGeometry


@pytest.mark.parametrize("word", ["单击", "点一下", "双击", "右键", "帮我点一下吧"])
def test_exact_fast(word):
    assert not instant.is_pending_verb_prefix(word)
    assert instant.is_complete_fast_command(word)
    expected = "popup_edge" if sys.platform == "win32" and word == "点一下" else "blind_click"
    assert instant.match(word).kind == expected


@pytest.mark.parametrize("word", ["停止监听", "休息一下", "关闭监听"])
def test_stop(word):
    assert voice.is_stop_voice_command(word)
    assert not instant.is_pending_verb_prefix(word)


def test_pending():
    assert "点击" in instant.INCOMPLETE_PREFIXES
    assert not instant.is_complete_fast_command("点击")
    assert instant.match("打开") is None
    assert instant.match("点击") is None
    assert instant.split_chinese_chain("打开设置然后点击") == ["打开设置", "点击"]
    for text in ("点击", "打开设置然后点击", "点击这个", "打开一下"):
        assert instant.is_pending_verb_prefix(text)
    for verb in ("单击", "点击", "点一下", "双击", "右键"):
        intent = instant.match(verb + "设置")
        assert intent.kind == "click_text" and intent.text == "设置"


class InlinePool:
    def __init__(self, **kwargs):
        pass

    def submit(self, fn, audio):
        future = Future()
        future.set_result(fn(audio))
        return future

    def shutdown(self, **kwargs):
        pass


@pytest.mark.parametrize("word,resume,expected,tail", [
    ("单击", False, "单击", 260), ("点击", False, "点击", 760), ("点击", True, "点击设置", 260),
])
def test_voice_tail(monkeypatch, word, resume, expected, tail):
    np = pytest.importorskip("numpy")
    assert (voice.DEFAULT_EARLY_STOP_SILENCE_S, voice.DEFAULT_END_SILENCE_S,
            voice.PENDING_VERB_END_SILENCE_S) == (0.26, 0.42, 0.75)
    monkeypatch.setattr(voice, "ThreadPoolExecutor", InlinePool)
    monkeypatch.setattr(voice, "speech_band_ratio", lambda frame: 0.8)
    loud = np.full(voice.CHUNK_SAMPLES, 0.2, dtype="float32")
    weak = np.full_like(loud, voice._threshold(0.002) * 0.9)
    frames = [loud] * 18 + ([weak] * 25 + [loud] * 18 if resume else []) + [weak] * 60
    read = Mock(side_effect=frames)
    mic = SimpleNamespace(is_running=lambda: True, get_pre_roll=list,
                          get_noise_floor=lambda: 0.002, read_chunk=read)
    engine = voice.LocalVoiceEngine()
    engine._recognizer = object()
    engine.transcribe_samples = lambda audio: voice.VoiceResult(
        ok=True, text=expected if read.call_count > 43 else word, engine="mock")
    final = []
    result = engine.listen_once(warm_stream=mic, fast_command_matcher=instant.is_complete_fast_command,
                                on_interim=lambda t, done, ms: final.append(t) if done else None)
    assert result.ok and result.text == expected and final == [expected]
    assert result.metrics.tail_wait_ms == tail
    assert read.call_count == 18 + (43 if resume else 0) + tail // 20


@pytest.mark.parametrize("case", ["valid", "zero", "self", "shell", "min", "flat", "conversion"])
def test_client_point(monkeypatch, case):
    api = Mock()
    api.IsIconic.return_value = case == "min"

    def client(hwnd, rect):
        rect._obj.right = 980 if case != "flat" else 0
        rect._obj.bottom = 560
        return True

    def convert(hwnd, pt):
        pt._obj.x += 110
        pt._obj.y += 80
        return case != "conversion"

    api.GetClientRect.side_effect = client
    api.ClientToScreen.side_effect = convert
    info = win.ForegroundWindowInfo(0 if case == "zero" else 10, 10, "Editor",
                                     "Progman" if case == "shell" else "Editor", 2, "", False,
                                     "self_process" if case == "self" else None)
    monkeypatch.setattr(win, "ensure_dpi_aware", Mock())
    monkeypatch.setattr(win, "_window_api", lambda: api)
    monkeypatch.setattr(win, "inspect_foreground_window", lambda: info)
    pick = Mock(return_value=DisplayGeometry(1, 0, 0, 1920, 1080, 1, True))
    monkeypatch.setattr(displays, "pick_display", pick)
    assert win.get_blind_click_point() == ((600, 360) if case == "valid" else (960, 540))
    if case != "valid":
        pick.assert_called_once_with(1)


HIT = ocr.OCRMatch("设置", "设置", 1, 111, 222, 40, 20)
ROI = (10, 20, 300, 400)


@pytest.fixture
def rig(monkeypatch):
    images = [Image.new("RGB", (400, 400), i) for i in range(6)]
    h = SimpleNamespace(hwnd=10, generation=0, switch=KillSwitch(), images=images,
                        grab=Mock(side_effect=images), find=Mock(return_value=HIT),
                        stretch=Mock(return_value=images[-1]), events=Mock(), logs=[],
                        sleep=AsyncMock(return_value=False), release=Mock())
    controller = ctrl.TriAgentController(Config())
    for key in ("MOVE", "HOLD", "POST"):
        monkeypatch.delenv(f"FREEFALL_CLICK_{key}_MS", raising=False)
    monkeypatch.setattr(ctrl, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ctrl, "_async_interruptible_sleep", h.sleep)
    monkeypatch.setattr(win, "inspect_foreground_window", lambda: SimpleNamespace(hwnd=h.hwnd, pid=os.getpid() + 1))
    monkeypatch.setattr(win, "_check_pid_uipi_blocked", lambda pid: False)
    monkeypatch.setattr(win, "get_active_target_window_rect", lambda: ROI)
    monkeypatch.setattr(win, "get_blind_click_point", lambda: (600, 360))
    monkeypatch.setattr(win, "get_double_click_interval_ms", lambda: 50)
    monkeypatch.setattr(win, "inspect_window_at", lambda x, y: {})
    monkeypatch.setattr(win, "focus_window_at", Mock())
    monkeypatch.setattr(win, "decide_click_count_at", lambda *a, **kw: win.ClickDecision(1, "test"))
    monkeypatch.setattr(displays, "pick_display", lambda idx: DisplayGeometry(1, 0, 0, 400, 400, 1, True))
    monkeypatch.setattr(backends, "make_backend", lambda prefer: SimpleNamespace(grab=h.grab))
    monkeypatch.setattr(backend, "make_input_backend", lambda live: h.events)
    monkeypatch.setattr(ocr, "find_text_on_image", h.find)
    monkeypatch.setattr(ocr, "stretch_image_contrast", h.stretch)
    monkeypatch.setattr(ocr, "clear_ocr_cache", h.events.clear)
    release = Executor.release_all

    def track(executor):
        h.release()
        return release(executor)

    monkeypatch.setattr(Executor, "release_all", track)
    h.controller = controller
    h.run = lambda text="点击设置", **kwargs: controller.dispatch(
        "screen", text, live=True, killswitch=h.switch, on_log=h.logs.append,
        voice_cancelled=lambda: h.generation != 0, **kwargs)
    return h


@pytest.mark.parametrize("text,button,count", [
    ("点击", "left", 1), ("点一下", "left", 1), ("单击", "left", 1),
    ("双击", "left", 2), ("右键", "right", 1),
])
def test_blind(rig, text, button, count):
    if text == "点击":
        assert rig.run(text).meta["incomplete"]
        rig.events.post.assert_not_called()
        return
    if text == "点一下":
        assert instant.match(text).kind == "popup_edge"
        return
    assert rig.run(text).ok
    rig.grab.assert_not_called()
    rig.find.assert_not_called()
    events = [c.args[0] for c in rig.events.post.call_args_list]
    assert [e.kind for e in events] == ["mouse_move"] + ["mouse_down", "mouse_up"] * count
    assert all((e.x, e.y) == (600, 360) for e in events)
    assert all(e.button == button for e in events[1:])
    delays = [c.args[0] for c in rig.sleep.await_args_list]
    assert delays[:2] == [0.020, 0.045 if count == 2 else 0.050] and delays[-1] == 0.005
    if count == 2:
        assert 0 < delays[2] < win.get_double_click_interval_ms() / 1000 - delays[1]
    assert rig.events.clear.call_count == count
    assert rig.events.mock_calls[-1] == call.clear()
    rig.release.assert_called_once()


@pytest.mark.parametrize("misses", [0, 2, 4, 5])
def test_retry(rig, misses):
    assert (ctrl.OCR_RESCAN_MAX_RETRIES, ctrl.OCR_RESCAN_INTERVAL_MS) == (4, 260)
    rig.find.side_effect = [None] * misses + [HIT]
    assert rig.run().ok
    assert rig.grab.call_count == min(5, misses + 1)
    assert rig.find.call_count == misses + 1
    for i, c in enumerate(rig.find.call_args_list):
        assert c.args[0] is rig.images[i] and c.args[1] == "设置"
        assert c.kwargs == dict(focus_rect=ROI, exclude_rect=None, bypass_cache=i > 0)
    assert [c.args[0] for c in rig.sleep.await_args_list] == [0.10] * min(4, misses) + [0.020, 0.050, 0.005]
    if misses == 5:
        rig.stretch.assert_called_once_with(rig.images[4])
    else:
        rig.stretch.assert_not_called()
    assert rig.events.mock_calls[-1] == call.clear()
    down = rig.events.post.call_args_list[1].args[0]
    assert (down.x, down.y) == HIT.center


@pytest.mark.parametrize("change", ["hwnd", "generation", "stop"])
@pytest.mark.parametrize("stage", ["wait", "late", "blind"])
def test_cancel(rig, monkeypatch, change, stage):
    def cancel():
        if change == "stop":
            rig.switch.trigger("test")
        else:
            setattr(rig, change, 20)
        return 600, 360

    async def wait(delay, guard):
        if stage == "wait":
            cancel()
        return guard.stopped

    def find(*args, **kwargs):
        if not kwargs["bypass_cache"]:
            return None
        cancel()
        return HIT

    monkeypatch.setattr(win, "get_blind_click_point", cancel)
    rig.sleep.side_effect = wait
    rig.find.side_effect = find
    res = rig.run("单击" if stage == "blind" else "点击设置")
    assert not res.ok and res.meta["cancelled"]
    if stage != "blind":
        assert (res.channel, res.model) == ("instant-ocr", "windows-ocr (zh-CN)")
    assert rig.grab.call_count == {"wait": 1, "late": 2, "blind": 0}[stage]
    assert all("未在" not in log for log in rig.logs)
    rig.events.post.assert_not_called()
    rig.release.assert_called_once()


def test_release_on_interrupt(rig):
    rig.find.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        rig.run()
    rig.events.post.assert_not_called()
    rig.release.assert_called_once()


def test_ocr_error_falls_back(rig, monkeypatch):
    import asyncio
    from freefall import providers, tasks, telemetry

    rig.find.side_effect = RuntimeError("offline")
    monkeypatch.setattr(ctrl, "load_config", lambda **kw: Config())
    monkeypatch.setattr(tasks, "TaskStore", Mock())
    monkeypatch.setattr(telemetry, "Telemetry", Mock())
    provider = Mock(side_effect=RuntimeError("vision stub"))
    monkeypatch.setattr(providers, "get_provider", provider)
    res = asyncio.run(rig.controller.run_screen_task(
        "点击设置", live=True, provider_spec="chatgpt:", killswitch=rig.switch, on_log=rig.logs.append))
    assert res.channel == "freefall-screen" and res.error == "vision stub"
    provider.assert_called_once()
    assert "本地 OCR 暂不可用(offline)，回退 Codex 视觉" in rig.logs
    assert not any("未在" in msg for msg in rig.logs)
    rig.events.post.assert_not_called()
    rig.release.assert_called_once()


def test_chain_wait_budget(rig, monkeypatch):
    run = AsyncMock(wraps=rig.controller.run_screen_task)
    monkeypatch.setattr(rig.controller, "run_screen_task", run)
    assert rig.run("点击设置然后点击设置").ok
    assert [c.kwargs["ocr_wait_s"] for c in run.await_args_list[1:]] == [0.0, 12.0]
    assert rig.grab.call_count == 2
    assert all(c.args[0] != 0.26 for c in rig.sleep.await_args_list)


@pytest.mark.parametrize("deadline", [False, True])
def test_wait_beyond_four_rescans(rig, monkeypatch, deadline):
    now = 0.0

    async def advance(delay, guard):
        nonlocal now
        now += delay
        return guard.stopped

    monkeypatch.setattr(ctrl, "time", SimpleNamespace(monotonic=lambda: now, perf_counter=lambda: now))
    rig.sleep.side_effect = advance
    rig.find.side_effect = [None] * (6 if deadline else 5) + [HIT]
    assert rig.run(ocr_wait_s=1.2 if deadline else 12.0).ok
    assert rig.grab.call_count == 6
    assert all(c.kwargs["bypass_cache"] for c in rig.find.call_args_list[1:])
    assert sum(c.args[0] for c in rig.sleep.await_args_list[:5]) == pytest.approx(1.2 if deadline else 1.3)
    if deadline:
        rig.stretch.assert_called_once_with(rig.images[5])
    else:
        rig.stretch.assert_not_called()


@pytest.mark.parametrize("destination", [200, 300])
def test_focus_transition(rig, monkeypatch, destination):
    rig.hwnd = 100
    monkeypatch.setattr(win, "inspect_window_at", lambda x, y: {"hwnd": 200})
    monkeypatch.setattr(win, "focus_window_at", lambda x, y: setattr(rig, "hwnd", destination))
    res = rig.run()
    if destination == 200:
        assert res.ok and rig.events.post.call_count == 3
    else:
        assert res.meta["cancelled"]
        rig.events.post.assert_not_called()


@pytest.mark.parametrize("cls", ["Progman", "WorkerW"])
def test_blind_desktop_activation(rig, monkeypatch, cls):
    monkeypatch.setattr(win, "inspect_window_at", lambda x, y: {"hwnd": 200, "class_name": cls})
    rig.events.post.side_effect = lambda e: setattr(rig, "hwnd", 200) if e.kind == "mouse_down" else None
    assert rig.run("双击").ok
    assert rig.events.post.call_count == 5


@pytest.mark.parametrize("info", [{"self_window": True}, {"pid": ctrl.os.getpid()}])
def test_blind_self_blocked(rig, monkeypatch, info):
    monkeypatch.setattr(win, "inspect_window_at", lambda x, y: info)
    assert not rig.run("单击").ok
    rig.events.post.assert_not_called()


def test_primary_origin(monkeypatch):
    monkeypatch.setattr(win, "ensure_dpi_aware", Mock())
    monkeypatch.setattr(win, "inspect_foreground_window", lambda: SimpleNamespace(hwnd=0))
    pick = Mock(return_value=DisplayGeometry(1, -1920, -1080, 1920, 1080, 1, True))
    monkeypatch.setattr(displays, "pick_display", pick)
    assert win.get_blind_click_point() == (-960, -540)
    pick.assert_called_once_with(1)


def test_switch_immediately_before_post(rig, monkeypatch):
    rig.find.side_effect = [None, HIT]
    monkeypatch.setattr(win, "focus_window_at", lambda x, y: setattr(rig, "hwnd", 20))
    assert rig.run().meta["cancelled"]
    rig.events.post.assert_not_called()
    rig.release.assert_called_once()


def test_late_result_cannot_repopulate_cleared_cache(monkeypatch):
    cache = ocr.OCRFrameCache()
    monkeypatch.setattr(ocr, "_OCR_CACHE", cache)
    original = cache.generation
    ocr.clear_ocr_cache()
    cache.put(ROI, "winrt_roi", "digest", [], generation=original)
    assert cache.get(ROI, "winrt_roi", "digest") is None


def test_post_error(rig):
    rig.events.post.side_effect = [None, RuntimeError("post"), None]
    with pytest.raises(RuntimeError, match="post"):
        rig.run("双击")
    rig.release.assert_called_once()
    assert rig.events.post.call_args.args[0].kind == "mouse_up"


@pytest.mark.parametrize("empty", [False, True])
def test_cache_and_roi(monkeypatch, empty):
    monkeypatch.setattr(ocr, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ocr, "_OCR_CACHE", ocr.OCRFrameCache(max_entries=40))
    img = Image.new("RGB", (800, 400))
    left, right = (0, 0, 300, 300), (500, 0, 800, 300)
    boxes = [ocr.OCRBox("设置", (x, 10, x + 20, 30)) for x in (10, 510)]

    def region(image, roi, tier, limit):
        return [] if empty else [b for b in boxes if roi[0] <= b.bbox[0] < roi[2]]

    read = Mock(side_effect=region)
    monkeypatch.setattr(ocr, "_read_region", read)

    def query(focus, exclude=None, bypass=False):
        return ocr.find_text_on_image(img, "设置", focus_rect=focus, exclude_rect=exclude, bypass_cache=bypass)

    first = query(right)
    before = read.call_count
    query(right)
    assert read.call_count == before
    other = query(left)
    assert read.call_count == before * 2
    fallback = query(left, left)
    assert read.call_count == before * 3 + (0 if empty else 1)
    if not empty:
        assert first.center == fallback.center == (520, 20)
        assert other.center == (20, 20) and fallback.tier == "winrt_full"
    else:
        assert first is other is fallback is None
    before = read.call_count
    query(right, bypass=True)
    assert read.call_count > before


@pytest.mark.parametrize("char", ["是", "否", "好"])
def test_confirm(char, monkeypatch):
    assert ocr.CONFIRM_SINGLE_CHAR_WHITELIST == frozenset({"是", "否", "好"})
    phonetic = Mock()
    monkeypatch.setattr(ocr, "_pinyin_keys", phonetic)
    for text in [char, " 【" + char + "】 ", "(" + char + ")", "[" + char + "]", "（" + char + "）"]:
        assert ocr.match_ocr_boxes(char, [ocr.OCRBox(text, ROI)]).matched_text == text
    for text in ["事", "号", "某" + char, char + "按钮", "这里" + char + "吗", "长段落" + char + "正文"]:
        assert ocr.match_ocr_boxes(char, [ocr.OCRBox(text, ROI)]) is None
    assert ocr.match_ocr_boxes("关", [ocr.OCRBox("观", ROI)]) is None
    assert ocr.match_ocr_boxes("关", [ocr.OCRBox("关", ROI)]).score == 1
    phonetic.assert_not_called()


def test_contrast():
    img = Image.new("RGB", (10, 10), "gray")
    assert ocr.stretch_image_contrast(img).tobytes() == img.tobytes()
    img.paste((130, 130, 130), (0, 0, 5, 10))
    assert ocr.stretch_image_contrast(img).getextrema()[0] == (0, 255)
    assert img.getextrema()[0] == (128, 130)


@pytest.mark.parametrize("x,y,w,h", [(0, 0, 1920, 1080), (-1920, 0, 3840, 1080), (0, -1080, 1920, 2160)])
def test_virtual_screen(x, y, w, h):
    assert normalize_absolute(x, y, x, y, w, h) == (0, 0)
    assert normalize_absolute(x + w - 1, y + h - 1, x, y, w, h) == (65535, 65535)
    assert normalize_absolute(x + (w - 1) / 2, y + (h - 1) / 2, x, y, w, h) == (32768, 32768)
    assert normalize_absolute(-99999, 99999, x, y, w, h) == (0, 65535)


@pytest.mark.parametrize("span", [-2, 0, 1])
def test_degenerate(span):
    assert normalize_absolute(100, 100, 0, 0, span, 101) == (0, 65535)
    assert normalize_absolute(100, 100, 0, 0, 101, span) == (65535, 0)
