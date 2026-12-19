"""Offline regressions for Explorer and game voice commands."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image

from freefall import _win32, instant, voice_win, win_app
from freefall.act.events import OSEvent
from freefall.agents import controller, text_planner
from freefall.capture import ocr_win as ocr
from freefall.types import DisplayGeometry
from test_v3_p0_blind_and_ocr import rig as click_rig
from test_windows_dual_track import rig as explorer
from test_windows_input import backend
from test_windows_popup_trio import rig as popup
from test_windows_voice_fast import InlinePool, listen, tone


@pytest.mark.parametrize("name", ["此电脑", "我的电脑"])
def test_this_pc_precedes_shortcut_and_focus(monkeypatch, name):
    launch = Mock()
    monkeypatch.setattr(controller.subprocess, "Popen", launch)
    monkeypatch.setattr(controller, "resolve_app_target", lambda *_: pytest.fail("app lookup"))
    assert controller.open_windows_target(instant.match("打开" + name).text)[0]
    assert launch.call_args.args[0] == ["explorer.exe", "shell:MyComputerFolder"]
    assert launch.call_args.kwargs["creationflags"] == controller.subprocess.CREATE_NO_WINDOW


@pytest.mark.parametrize("word", ["点击任意", "点击任意位置", "点击任意方向", "点任意位置", "随便点", "点一下"])
def test_blank_edge(popup, monkeypatch, word):
    monkeypatch.setattr(ocr, "search_text", lambda *a, **kw: pytest.fail("OCR"))
    result = popup.run(word)
    assert result.ok and result.channel == "instant-local" and result.meta["x"] < -1400
    popup.capture.grab_region.assert_called_once()


@pytest.mark.parametrize("word", ["关闭", "点击"])
def test_dangling(popup, word):
    result = popup.run(word, live=True)
    assert not result.ok and result.meta["incomplete"] and "随便点" in result.error
    popup.backend.post.assert_not_called()


@pytest.mark.parametrize("word", ["点击此", "打开我", "关闭窗", "双击此"])
def test_short_target(monkeypatch, word):
    monkeypatch.setattr(voice_win, "ThreadPoolExecutor", InlinePool)
    result, _ = listen([tone(700)] * 18 + [tone(0)] * 45, word, fast_command_matcher=lambda _: True)
    assert not result.metrics.early_stopped and result.metrics.tail_wait_ms >= 750


def test_mid_sentence_pause(monkeypatch):
    monkeypatch.setattr(voice_win, "ThreadPoolExecutor", InlinePool)

    def decode(audio):
        word = "点击此电脑" if len(audio) > 43 * voice_win.CHUNK_SAMPLES else "点击此"
        return voice_win.VoiceResult(ok=True, text=word, engine="fake")

    result, _ = listen([tone(700)] * 18 + [tone(0)] * 25 + [tone(900)] * 20 + [tone(0)] * 50,
                       decode, fast_command_matcher=instant.is_complete_fast_command)
    assert result.text == "点击此电脑"


@pytest.mark.parametrize("case", ["drive", "directory", "limit", "expired", "cancel", "ambiguous", "stop"])
def test_local_resume(monkeypatch, explorer, case):
    r = explorer
    now = [0]
    r.app.memory._clock = lambda: now[0]
    monkeypatch.setattr(text_planner, "api_key", lambda: "")
    opening = Mock(return_value=(False, "miss"))
    monkeypatch.setattr(controller, "open_windows_target", opening)
    monkeypatch.setattr(controller, "resolve_app_target", lambda *_: None)
    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda _: DisplayGeometry(1, 0, 0, 400, 400, 1, True))
    monkeypatch.setattr(_win32, "get_active_target_window_rect", lambda: None)
    capture = Mock()
    capture.grab.return_value = Image.new("RGB", (400, 400))
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda _: capture)
    find = Mock(return_value=ocr.OCRResult("empty"))
    monkeypatch.setattr(ocr, "search_text", find)
    assert not r.run("打开我的世界").ok
    opening.assert_called_once_with("我的世界")
    assert r.app.memory.active_goal == "我的世界"
    assert find.call_count == 2 and find.call_args.kwargs["timeout_s"] <= 1.8
    assert find.call_args.args[1] == "我的世界"
    r.title = "本地磁盘 (D:)"
    r.boxes = [ocr.OCRBox("我的世界", (-1300, -150, -1240, -110))]
    task = "进入D盘"
    if case == "directory":
        r.title = "游戏"
        opening.return_value = (True, "Opened folder D:/游戏")
        task = "打开游戏文件夹"
    elif case == "limit":
        r.app.max_steps = 1
    elif case == "expired":
        now[0] = 60
    elif case == "cancel":
        r.run("取消")
    elif case == "ambiguous":
        r.boxes *= 2
    elif case == "stop":
        r.observe.side_effect = lambda *a, **kw: r.switch.trigger("stop") or []
    result = r.run(task)
    if case in ("drive", "directory"):
        assert result.ok and result.meta["steps"] == 2
        assert [c.args[0].kind for c in r.backend.post.call_args_list] == [
            "mouse_move", "mouse_down", "mouse_up", "mouse_down", "mouse_up"]
    else:
        r.backend.post.assert_not_called()
    assert bool(r.app.memory.active_goal) == (case in ("limit", "ambiguous"))
    assert not r.messages


def test_same_root_and_timing(click_rig, monkeypatch):
    info = SimpleNamespace(hwnd=11, root_hwnd=10)
    monkeypatch.setattr(_win32, "inspect_foreground_window", lambda: info)
    monkeypatch.setattr(_win32, "root_window", lambda hwnd: 10)
    monkeypatch.setattr(_win32, "inspect_window_at", lambda *a: {"hwnd": 10})
    monkeypatch.setattr(_win32, "focus_window_at", lambda *a: setattr(info, "hwnd", 12))
    assert click_rig.run("点击开始唤醒").ok
    assert [c.args[0] for c in click_rig.sleep.await_args_list][:2] == [0.02, 0.05]


@pytest.mark.parametrize("offset,hwnd,reason", [(6, 10, ""), (7, 10, "cursor_moved"), (0, 11, "occluded")])
def test_mouse_down_recheck(backend, monkeypatch, offset, hwnd, reason):
    device, sent = backend
    device.expected_hwnd = 10

    def cursor(point):
        point._obj.x, point._obj.y = -100 + offset, 200
        return True

    device._user32.GetCursorPos = cursor
    monkeypatch.setattr(_win32, "inspect_window_at", lambda *a: {"hwnd": hwnd})
    event = OSEvent("mouse_down", -100, 200, reposition=False)
    if reason:
        with pytest.raises(InterruptedError, match=reason):
            device.post(event)
        assert not sent
    else:
        device.post(event)
        assert sent


def test_toast_lock(monkeypatch):
    app = win_app.FreefallWindowsApp.__new__(win_app.FreefallWindowsApp)
    app.toast_label = Mock()
    app._last_toast_state = ("", "")
    now = [0]
    monkeypatch.setattr(win_app, "time", SimpleNamespace(monotonic=lambda: now[0]))
    app._set_toast("未找到", win_app.ERR)
    for now[0] in (0.1, 2.199):
        app._set_toast("听令中", win_app.OK)
        assert app._last_toast_state[0] == "未找到"
    now[0] = 2.2
    app._set_toast("听令中", win_app.OK)
    assert app._last_toast_state[0] == "听令中"


def test_ocr_logs_both_engines(click_rig):
    click_rig.find.return_value = ocr.OCRResult("timeout")
    assert not click_rig.run().ok
    assert any("预热" in line for line in click_rig.logs)
    assert any("WinRT=" in line and "RapidOCR=" in line for line in click_rig.logs)


def test_ocr_tier_measurements(monkeypatch):
    monkeypatch.setattr(ocr, "_read_region", Mock(side_effect=[
        [], [ocr.OCRBox("设置", (10, 20, 60, 40))]]))
    timing = {}
    result = ocr.search_text(Image.new("RGB", (300, 200)), "设置", timing=timing, bypass_cache=True)
    assert result.status == "ok"
    assert timing["WinRT"] > 0 and timing["RapidOCR"] > 0 and "active" not in timing


def test_window_change_reason(click_rig, monkeypatch):
    monkeypatch.setattr(_win32, "focus_window_at", lambda *a: setattr(click_rig, "hwnd", 20))
    result = click_rig.run()
    assert result.meta["reason"] == "window_changed"
    assert any("window_changed" in line for line in click_rig.logs)
    click_rig.events.post.assert_not_called()
