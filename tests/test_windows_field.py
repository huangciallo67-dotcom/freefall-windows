"""Offline regressions for Explorer and game voice commands."""
import os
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


@pytest.mark.parametrize("word", ["点击任意", "点击任意方向", "随便点", "点一下"])
def test_blank_edge(popup, monkeypatch, word):
    monkeypatch.setattr(ocr, "search_text", lambda *a, **kw: pytest.fail("OCR"))
    result = popup.run(word)
    assert result.ok and result.channel == "instant-local" and result.meta["x"] < -1400
    popup.capture.grab_region.assert_called_once()


@pytest.mark.parametrize("word", [
    "点击任意区域", "点击任意位置", "点击任意地方", "点击任意界面", "点击任意屏幕",
    "点任意区域", "点任意位置", "点任意地方", "点任意界面", "点任意屏幕", "点任意见面",
    "点一下任意界面", "任意界面", "任意屏幕", "任意区域",
    "空白界面", "空白屏幕", "点击空白界面", "点空白界面", "点一下空白界面",
    "点击空白处", "点空白处", "点一下空白处", "点一下空白", "随便点一下", "点一下屏幕",
    "即任意界面", "即任意见面", "即任意区域", "即任意位置", "点击任意见面",
    "请点击任意区域吧", "点击 任意区域",
])
def test_click_anywhere_routes_without_ocr_or_capture(popup, monkeypatch, word):
    assert instant.match(word) == instant.Intent("click_anywhere")
    assert instant.is_complete_fast_command(word)
    assert controller.classify_target(word) == "screen"
    monkeypatch.setattr(ocr, "search_text", lambda *a, **kw: pytest.fail("OCR"))
    monkeypatch.setattr(ocr, "find_text_on_image", lambda *a, **kw: pytest.fail("OCR"))
    monkeypatch.setattr("freefall.capture.displays.cursor_position", lambda: (-1000, 440))
    result = popup.run(word, live=True)
    assert result.ok and result.channel == "instant-local"
    assert (result.meta["x"], result.meta["y"]) == (-1000, 440)
    assert result.meta["click_anywhere"] is True and result.meta["ocr"] is False
    popup.capture.grab_region.assert_not_called()
    popup.capture.grab.assert_not_called()
    assert [c.args[0].kind for c in popup.backend.post.call_args_list] == [
        "mouse_move", "mouse_down", "mouse_up",
    ]
    assert all((c.args[0].x, c.args[0].y) == (-1000, 440) for c in popup.backend.post.call_args_list)


def test_click_anywhere_preserves_normal_text_clicks():
    for phrase, expected in (
        ("点击设置", "设置"),
        ("点击开始游戏", "开始游戏"),
        ("点击区域设置", "区域设置"),
        ("点击界面设置", "界面设置"),
    ):
        got = instant.match(phrase)
        assert got is not None and got.kind == "click_text" and got.text == expected
    for non_anywhere in ("愿意见面", "见面", "任意见面", "我们愿意见面"):
        got = instant.match(non_anywhere)
        assert got is None or got.kind != "click_anywhere"


def test_click_anywhere_behind_hud_dodges_exclude_rect(popup, monkeypatch):
    import os

    own_tk = _win32.ForegroundWindowInfo(
        90, 90, "TkTopLevel", "TkTopLevel", os.getpid(), "Freefall", False, "self_process",
    )
    game = _win32.ForegroundWindowInfo(
        77, 77, "UnityWndClass", "UnityWndClass", os.getpid() + 10, "明日方舟", False, None,
    )
    inspect_target = Mock(return_value=(game, (0, 0, 2560, 1600)))
    monkeypatch.setattr(_win32, "inspect_foreground_window", lambda: own_tk)
    monkeypatch.setattr(_win32, "inspect_ocr_target", inspect_target)
    monkeypatch.setattr("freefall.capture.displays_win.popup_client_rect", lambda hwnd: (0, 0, 2560, 1600))
    monkeypatch.setattr(_win32, "inspect_window_at", lambda x, y: {"hwnd": 77})
    focus = Mock(return_value=77)
    monkeypatch.setattr(_win32, "focus_window_at", focus)
    monkeypatch.setattr("freefall.capture.displays.cursor_position", lambda: (1280, 1152))
    monkeypatch.setattr(ocr, "search_text", lambda *a, **kw: pytest.fail("OCR"))

    # Bottom-center Freefall HUD covers primary (1280, 1280), so fallback picks (1280, 1152).
    res = popup.run("点击任意区域", live=True, exclude_rect=(746, 1270, 2070, 1600))
    assert res.ok and (res.meta["x"], res.meta["y"]) == (1280, 1152)
    assert inspect_target.call_count == 2
    focus.assert_called_once_with(1280, 1152)
    popup.capture.grab_region.assert_not_called()
    assert [c.args[0].kind for c in popup.backend.post.call_args_list] == [
        "mouse_move", "mouse_down", "mouse_up",
    ]


@pytest.mark.parametrize("case", [
    "uipi_fg", "uipi_behind_hud", "console_fg", "console_behind_hud",
    "desktop_fg", "esc_stop", "hook_error", "occluded_third_party",
    "cursor_moved", "window_moved_mid_click",
])
def test_click_anywhere_security_guardrails(popup, monkeypatch, case):
    import os
    from freefall.act.interrupt import UserInputMonitor
    from freefall.safety import KillSwitch

    own_tk = _win32.ForegroundWindowInfo(
        90, 90, "TkTopLevel", "TkTopLevel", os.getpid(), "Freefall", False, "self_process",
    )
    switch = KillSwitch()
    if case == "uipi_fg":
        fg = _win32.ForegroundWindowInfo(17, 17, "UnityWndClass", "UnityWndClass", os.getpid() + 1, "Game", True, None)
        monkeypatch.setattr(_win32, "inspect_foreground_window", lambda: fg)
    elif case == "uipi_behind_hud":
        uipi_app = _win32.ForegroundWindowInfo(17, 17, "UnityWndClass", "UnityWndClass", os.getpid() + 1, "Game", True, None)
        monkeypatch.setattr(_win32, "inspect_foreground_window", lambda: own_tk)
        monkeypatch.setattr(_win32, "inspect_ocr_target", lambda: (uipi_app, (0, 0, 1200, 800)))
    elif case == "console_fg":
        con = _win32.ForegroundWindowInfo(
            17, 17, "CASCADIA_HOSTING_WINDOW_CLASS", "CASCADIA_HOSTING_WINDOW_CLASS", os.getpid() + 1, "PS", False, None,
        )
        monkeypatch.setattr(_win32, "inspect_foreground_window", lambda: con)
    elif case == "console_behind_hud":
        con = _win32.ForegroundWindowInfo(
            17, 17, "ConsoleWindowClass", "ConsoleWindowClass", os.getpid() + 1, "cmd", False, None,
        )
        monkeypatch.setattr(_win32, "inspect_foreground_window", lambda: own_tk)
        monkeypatch.setattr(_win32, "inspect_ocr_target", lambda: (con, (0, 0, 1200, 800)))
    elif case == "desktop_fg":
        desk = _win32.ForegroundWindowInfo(17, 17, "Progman", "Progman", os.getpid() + 1, "", False, "protected_shell")
        monkeypatch.setattr(_win32, "inspect_foreground_window", lambda: desk)
    elif case == "esc_stop":
        switch.trigger("Esc pressed twice")
    elif case == "hook_error":
        monkeypatch.setattr(UserInputMonitor, "start", lambda self: setattr(self, "error", "hook_unavailable"))
    elif case == "occluded_third_party":
        monkeypatch.setattr(_win32, "inspect_window_at", lambda x, y: {"hwnd": 999})
    elif case == "cursor_moved":
        monkeypatch.setattr("freefall.capture.displays.cursor_position", lambda: (-900, 440))
    elif case == "window_moved_mid_click":
        monkeypatch.setattr("freefall.capture.displays.cursor_position", lambda: (-1000, 440))
        rects = [(-1600, -200, -400, 600), (-1600, -200, -400, 600), (-1500, -100, -300, 700)]
        monkeypatch.setattr("freefall.capture.displays_win.popup_client_rect", lambda hwnd: rects.pop(0))

    res = popup.run("点击任意区域", live=True, killswitch=switch)
    assert not res.ok
    if case.startswith("uipi"):
        assert res.meta["uipi_blocked"] is True
    elif case.startswith("console"):
        assert res.meta["reason"] == "console_window"
    elif case == "esc_stop":
        assert res.meta["cancelled"] is True
    elif case == "occluded_third_party":
        assert res.meta["reason"] == "occluded"
    elif case == "cursor_moved":
        assert res.meta["cancelled"] is True and res.meta["reason"] == "cursor_moved"
    elif case == "window_moved_mid_click":
        assert res.meta["cancelled"] is True and res.meta["reason"] == "window_changed"
    else:
        assert res.meta["blocked"] is True
    popup.capture.grab_region.assert_not_called()
    if case in ("cursor_moved", "window_moved_mid_click"):
        assert [c.args[0].kind for c in popup.backend.post.call_args_list] == ["mouse_move"]
    else:
        popup.backend.post.assert_not_called()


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
    info = SimpleNamespace(hwnd=11, root_hwnd=10, pid=os.getpid() + 1)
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

def test_drive_homophones_and_no_early_prefix():
    assert instant.extract_drive_letter("地盘") == "D"
    assert instant.extract_drive_letter("新家园第一") == "D"
    assert instant.extract_drive_letter("新家眷第一") == "D"
    assert not instant.is_complete_fast_command("打开新加卷")
    assert not instant.is_complete_fast_command("打开新家眷")
    assert instant.is_complete_fast_command("打开地盘")


def test_local_resume_cjk_spaces_and_render_retry(monkeypatch, explorer):
    r = explorer
    monkeypatch.setattr(text_planner, "api_key", lambda: "")
    monkeypatch.setattr(controller, "open_windows_target", Mock(return_value=(False, "miss")))
    monkeypatch.setattr(controller, "resolve_app_target", lambda *_: None)
    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda _: DisplayGeometry(1, 0, 0, 400, 400, 1, True))
    monkeypatch.setattr(_win32, "get_active_target_window_rect", lambda: None)
    capture = Mock()
    capture.grab.return_value = Image.new("RGB", (400, 400))
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda _: capture)
    monkeypatch.setattr(ocr, "search_text", Mock(return_value=ocr.OCRResult("empty")))
    assert not r.run("打开我的世界").ok
    r.title = "新加卷 (D:)"
    calls = [0]
    def delayed_boxes(*a, **kw):
        calls[0] += 1
        return [] if calls[0] == 1 else [ocr.OCRBox("我 的 世 界", (-1300, -150, -1240, -110))]
    r.observe.side_effect = delayed_boxes
    result = r.run("打开地盘")
    assert result.ok and result.meta["steps"] == 2 and calls[0] == 2
    assert [c.args[0].kind for c in r.backend.post.call_args_list] == [
        "mouse_move", "mouse_down", "mouse_up", "mouse_down", "mouse_up"]


@pytest.fixture
def explorer_ocr(monkeypatch, explorer):
    monkeypatch.setattr(controller, "open_windows_target", lambda name: (False, "miss"))
    monkeypatch.setattr(controller, "resolve_app_target", lambda name: None)
    monkeypatch.setattr("freefall.capture.displays.pick_display",
                        lambda _: DisplayGeometry(1, 0, 0, 2560, 1600, 1, True))
    monkeypatch.setattr(_win32, "get_active_target_window_rect", lambda: (100, 50, 2460, 1500))
    capture = Mock()
    capture.grab.return_value = Image.new("RGB", (2560, 1600))
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda _: capture)
    monkeypatch.setattr(ocr, "_OCR_CACHE", ocr.OCRFrameCache())
    monkeypatch.setattr(ocr, "take_prefetched_match", lambda *args: None)
    # Offline rig uses synthetic hwnd=17; stub Tier 0 as an empty UIA tree instead of probing live Win32.
    fake_tier0 = SimpleNamespace(
        generation=0,
        snapshot=lambda hwnd, *a, **kw: (
            controller.uia_tier0.SnapshotResult("empty_tree", hwnd, (), 1, False, 0.0) if hwnd == 17
            else controller.uia_tier0.SnapshotResult("unknown_integrity", hwnd, (), 0, False, 0.0)
        ),
        cancel=lambda: 0,
        close=lambda timeout_s=0: None,
    )
    monkeypatch.setattr(controller.uia_tier0, "Tier0Provider", lambda **kw: fake_tier0)
    explorer.title = "此电脑"
    return explorer


@pytest.mark.parametrize("rect,tier", [((100, 50, 2460, 1500), "winrt_roi"), (None, "winrt_full")])
def test_explorer_miss_does_not_exhaust_six_tiers(monkeypatch, explorer_ocr, rect, tier):
    monkeypatch.setattr(_win32, "get_active_target_window_rect", lambda: rect)
    read = Mock(return_value=[ocr.OCRBox("本地磁盘", (180, 160, 260, 210))])
    monkeypatch.setattr(ocr, "_read_region", read)
    result = explorer_ocr.run("打开我的世界")
    assert result.meta["status"] == "miss" and not result.meta["timed_out"]
    assert result.meta["ocr_ms"] > 0
    assert [c.args[2:] for c in read.call_args_list] == [(tier, 2560)]
    assert explorer_ocr.app.memory.pending_open == "我的世界"
    explorer_ocr.backend.post.assert_not_called()


def test_explorer_slow_pass_skips_unaffordable_retry(monkeypatch, explorer_ocr):
    now = [0.0]
    monkeypatch.setattr(controller, "time", SimpleNamespace(perf_counter=lambda: now[0]))

    def scan(*args, **kw):
        assert kw["timeout_s"] <= 1.8
        now[0] += 0.83
        return ocr.OCRResult("empty")

    find = Mock(side_effect=scan)
    monkeypatch.setattr(ocr, "search_text", find)
    result = explorer_ocr.run("打开我的世界")
    assert result.meta["ocr_ms"] == pytest.approx(830)
    assert result.meta["status"] == "miss" and not result.meta["timed_out"]
    find.assert_called_once()
    assert "OCR 830" in win_app.FreefallWindowsApp._format_metrics_badge(None, result)


@pytest.mark.parametrize("raised", [False, True])
def test_timeout_with_hud_in_foreground(monkeypatch, explorer_ocr, raised):
    app_info = _win32.inspect_foreground_window()
    hud = _win32.ForegroundWindowInfo(90, 90, "Tk", "Tk", 1, "Freefall", False, "self_process")
    monkeypatch.setattr(_win32, "inspect_foreground_window", lambda: hud)
    monkeypatch.setattr(_win32, "inspect_ocr_target", lambda: (app_info, (100, 50, 2460, 1500)))
    find = Mock(return_value=ocr.OCRResult("timeout"), side_effect=TimeoutError if raised else None)
    monkeypatch.setattr(ocr, "search_text", find)
    result = explorer_ocr.run("打开我的世界")
    assert find.call_args.kwargs["hwnd"] == app_info.root_hwnd
    assert result.error == "未找到「我的世界」，切换目录后将继续查找。"
    assert result.meta["timed_out"] and result.meta["ocr_ms"] > 0
    assert explorer_ocr.app.memory.pending_open == "我的世界"
    explorer_ocr.backend.post.assert_not_called()


def test_timeout_outside_explorer_reports_elapsed(monkeypatch, explorer_ocr):
    info = _win32.inspect_foreground_window()
    info.root_class_name = "UnityWndClass"
    monkeypatch.setattr(_win32, "inspect_foreground_window", lambda: info)
    monkeypatch.setattr(ocr, "search_text", Mock(return_value=ocr.OCRResult("timeout")))
    result = explorer_ocr.run("打开我的世界")
    assert result.meta["status"] == "miss" and result.meta["timed_out"] and result.meta["ocr_ms"] > 0
    assert explorer_ocr.app.memory.pending_open == "我的世界"


def test_explorer_cache_and_engine_failure(monkeypatch):
    image = Image.new("RGB", (360, 240))
    monkeypatch.setattr(ocr, "_OCR_CACHE", ocr.OCRFrameCache())
    read = Mock(side_effect=[OSError("language pack"), [ocr.OCRBox("我的世界", (10, 10, 90, 40))]])
    monkeypatch.setattr(ocr, "_read_region", read)
    assert ocr.search_text(image, "我的世界", mode="explorer").match.tier == "rapid_fast"
    read.side_effect = [[ocr.OCRBox("我的世界", (10, 10, 90, 40))]]
    assert not ocr.search_text(image, "我的世界", mode="explorer").match.cache_hit
    assert ocr.search_text(image, "我的世界", mode="explorer").match.cache_hit
    assert read.call_count == 3


@pytest.mark.parametrize("find,drive", [("找我的世界", "打开地盘"), ("找一下我的世界", "进D盘"),
                                        ("找一下我的世界文件夹", "打开D盘")])
def test_find_then_drive_prefers_main_pane(explorer, monkeypatch, find, drive):
    monkeypatch.setattr(text_planner, "api_key", lambda: "")
    r = explorer
    first = r.run(find)
    assert first.meta["status"] == "miss" and r.app.memory.pending_open == "我的世界"
    assert r.app.memory.snapshot()[-1].action_summary == "open_miss"
    r.backend.post.assert_not_called()
    r.title = "新加卷 (D:)"
    r.boxes = [ocr.OCRBox("我 的 世 界", (-1550, -160, -1470, -110)),
               ocr.OCRBox("我的世界", (-1300, -150, -1240, -110))]
    result = r.run(drive)
    assert result.ok and result.meta == {"status": "done", "steps": 2}
    assert not r.messages and not r.app.memory.pending_open
    events = [c.args[0] for c in r.backend.post.call_args_list]
    assert [e.kind for e in events] == ["mouse_move", "mouse_down", "mouse_up", "mouse_down", "mouse_up"]
    assert all((e.x, e.y) == (-1270, -130) for e in events)


@pytest.mark.parametrize("xs", [(-1550, -1450), (-1270, -1100), (-1550, -1270, -1270)])
def test_find_resume_ambiguous_never_clicks(explorer, xs):
    assert explorer.run("找我的世界").meta["status"] == "miss"
    explorer.title = "D盘"
    explorer.boxes = [ocr.OCRBox("我的世界", (x-30, -150, x+30, -110)) for x in xs]
    result = explorer.run("打开地盘")
    assert result.meta["status"] == "pending" and f"命中{len(xs)}处" in result.output
    explorer.backend.post.assert_not_called()
    assert explorer.app.memory.pending_open == "我的世界"


def test_find_visible_and_ctrl_f_are_distinct(explorer):
    explorer.boxes = [ocr.OCRBox("我 的 世 界", (-1300, -150, -1240, -110))]
    assert explorer.run("找我的世界").meta["status"] == "done"
    assert not explorer.messages and not explorer.app.memory.pending_open
    assert instant.match("查找") == instant.Intent("press", keys=("control", "f"))


@pytest.mark.parametrize("state", ["miss", "changed", "uipi", "visible"])
def test_find_behind_hud_never_clicks_background(explorer, monkeypatch, state):
    info = _win32.inspect_foreground_window()
    info.uipi_blocked = state == "uipi"
    hud = _win32.ForegroundWindowInfo(90, 90, "Tk", "Tk", 1, "Freefall", False, "self_process")
    monkeypatch.setattr(_win32, "inspect_foreground_window", lambda: hud)
    target = (info, explorer.rect)
    inspect = Mock(side_effect=[target, None if state == "changed" else target])
    monkeypatch.setattr(_win32, "inspect_ocr_target", inspect)
    if state == "visible":
        explorer.boxes = [ocr.OCRBox("我的世界", (-1300, -150, -1240, -110))]
    result = explorer.run("找一下我的世界")
    assert result.meta["status"] == ("miss" if state == "miss" else "blocked")
    assert bool(explorer.app.memory.pending_open) == (state == "miss")
    explorer.backend.post.assert_not_called()
    assert not explorer.messages


def test_local_find_sees_duplicates_beyond_model_limit(explorer):
    row = ocr.OCRBox("我的世界", (-1300, -150, -1240, -110))
    explorer.boxes = [row] + explorer.boxes * 179 + [row]
    assert len(text_planner.observe(False, None).boxes) == 180
    result = explorer.run("找我的世界")
    assert result.meta["status"] == "pending" and "命中2处" in result.output
    explorer.backend.post.assert_not_called()


@pytest.mark.parametrize("words", [
    ("我", "的", "世", "界"), ("我的", "世界"), ("我 的 世 界",),
    ("我的世界", "2026/12/19", "文件夹"),
    ("我", "的", "世", "界", "2026", "/", "1", "2", "／", "19", "19", "：", "10", "文", "件", "夹"),
])
def test_resume_name_bounds_and_logs(explorer, words):
    explorer.app.memory.record("打开我的世界", "open_miss", "我的世界")
    explorer.title = "新加卷 (D:)"
    boxes = []
    x = -1300
    for word in words:
        if word.startswith("2026"):
            x += 12
        end = x + 15 * len(word.replace(" ", ""))
        boxes.append(ocr.OCRBox(word, (x, -150, end, -110)))
        x = end
    explorer.observe.side_effect = [[], list(reversed(boxes))]
    logs = []
    result = explorer.app.dispatch("auto", "打开地盘", live=True, killswitch=explorer.switch, on_log=logs.append)
    assert result.ok and result.meta == {"status": "done", "steps": 2}
    assert any("boxes=0 matches=0" in line for line in logs)
    assert any(f"boxes={len(words)} matches=1" in line for line in logs)
    assert not explorer.app.memory.pending_open
    events = [call.args[0] for call in explorer.backend.post.call_args_list]
    assert [e.kind for e in events] == ["mouse_move", "mouse_down", "mouse_up", "mouse_down", "mouse_up"]
    assert all((e.x, e.y) == (-1270, -130) for e in events)


@pytest.mark.parametrize("tail", [" 2026/12/19 19:00 文件夹", " 2026-12-19", " 2026/12／19 19：10 文件夹", "  文件夹", " File folder"])
def test_explorer_details_click_only_name(explorer, tail):
    explorer.title = "本地磁盘 (D:)"
    explorer.app.memory.record("打开我的世界", "open_miss", "我的世界")
    row = "我的世界" + tail
    explorer.boxes = [ocr.OCRBox("我的世界", (-1560, -150, -1480, -110)),
                      ocr.OCRBox(row, (-1300, -150, -1300 + 15 * len(row), -110))]
    assert explorer.run("进入D盘").meta["status"] == "done"
    assert explorer.backend.post.call_args_list[0].args[0].x == -1270


@pytest.mark.parametrize("other", ["我的世界备份", "我的世界 备份", "我的世界.exe", "我的世界2026-12-19",
                                   "我的世界 文件夹备份", "我的世界 2026/12/19 应用程序", "旧我的世界"])
def test_explorer_no_substring_or_arbitrary_suffix(other):
    assert not ocr.explorer_label_boxes([ocr.OCRBox(other, (0, 0, 200, 20))], "我的世界")


def test_split_backup_and_separate_rows_never_match():
    boxes = [ocr.OCRBox("我的世界", (0, 0, 80, 20)), ocr.OCRBox("备份", (82, 0, 122, 20)),
             ocr.OCRBox("我的", (0, 40, 40, 60)), ocr.OCRBox("世界", (42, 80, 82, 100))]
    assert not ocr.explorer_label_boxes(boxes, "我的世界")


def test_real_observation_preserves_filename_boundaries(monkeypatch):
    capture = Mock()
    capture.grab_region.return_value = Image.new("RGB", (2400, 1200))
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda _: capture)
    monkeypatch.setattr(ocr, "_run_winrt_pass", lambda _: [
        ocr.OCRBox("我的", (200, 100, 240, 120)), ocr.OCRBox("世界", (242, 100, 282, 120)),
        ocr.OCRBox("文件夹", (292, 100, 352, 120))])
    raw = ocr.observe_window_boxes(17, (-2500, -400, -100, 800), use_prefetch=False, raw_words=True)
    assert len(raw) == 3
    assert [b.bbox for b in ocr.explorer_label_boxes(raw, "我的世界")] == [(-2300, -300, -2218, -280)]


@pytest.mark.parametrize("prefix", ["打开我的", "请打开你的。", "打开我们的", "打开她的", "打开新的", "点击我的"])
def test_possessive_waits_for_noun(monkeypatch, prefix):
    assert not instant.is_complete_fast_command(prefix)
    monkeypatch.setattr(voice_win, "ThreadPoolExecutor", InlinePool)
    voice, _ = listen([tone(700)] * 18 + [tone(0)] * 45, prefix, fast_command_matcher=lambda _: True)
    assert not voice.metrics.early_stopped and voice.metrics.tail_wait_ms >= 750


def test_open_my_world_after_half_second_pause(monkeypatch, explorer):
    monkeypatch.setattr(voice_win, "ThreadPoolExecutor", InlinePool)

    def decode(audio):
        text = "打开我的世界" if len(audio) > 43 * voice_win.CHUNK_SAMPLES else "打开我的"
        return voice_win.VoiceResult(ok=True, text=text, engine="fake")

    voice, _ = listen([tone(700)] * 18 + [tone(0)] * 25 + [tone(900)] * 20 + [tone(0)] * 50,
                      decode, fast_command_matcher=instant.is_complete_fast_command)
    assert voice.text == "打开我的世界" and instant.is_complete_fast_command(voice.text)
    assert instant.is_complete_fast_command("打开我的电脑")
    assert explorer.run("打开我的").meta["incomplete"]
    assert not explorer.app.memory.pending_open and not explorer.messages


@pytest.mark.parametrize("raw,code", [
    ("not json private-name", "invalid_json"),
    ({"action": "double_click_id", "id": 1000}, "invalid_id"),
    ({"action": "type_text", "text": "private-name"}, "unapproved_text"),
    ({"action": "press_key", "key": "alt+f4"}, "blocked_key"),
])
def test_planner_rejection_is_specific_and_private(explorer, monkeypatch, raw, code):
    monkeypatch.setenv("FREEFALL_SLOW_API_KEY", "mock-token-only")
    explorer.replies = [raw]
    logs = []
    result = explorer.app.dispatch("auto", "找一下文档", live=True, killswitch=explorer.switch, on_log=logs.append)
    assert not result.ok and result.meta["status"] == "invalid" and result.meta["reason"] == code
    assert any(code in line for line in logs)
    assert "private-name" not in str(logs) + result.error
    explorer.backend.post.assert_not_called()


@pytest.mark.parametrize("task,cls,hud", [
    ("打开我的世界", "Chrome_WidgetWin_1", False),
    ("找我的世界", "CASCADIA_HOSTING_WINDOW_CLASS", False),
    ("找一下我的世界", "Chrome_WidgetWin_1", True),
    ("打开我的世界", "ConsoleWindowClass", True),
])
def test_any_window_miss_then_d_drive(monkeypatch, explorer_ocr, task, cls, hud):
    r = explorer_ocr
    foreground = _win32.inspect_foreground_window
    info = _win32.ForegroundWindowInfo(91, 91, cls, cls, 2, "应用", False, None)
    own = _win32.ForegroundWindowInfo(90, 90, "Tk", "Tk", 1, "Freefall", False, "self_process")
    monkeypatch.setattr(_win32, "inspect_foreground_window", lambda: own if hud else info)
    monkeypatch.setattr(_win32, "inspect_ocr_target", lambda: (info, (100, 50, 2460, 1500)))
    read = Mock(return_value=[ocr.OCRBox("其他文字", (180, 160, 260, 210))])
    monkeypatch.setattr(ocr, "_read_region", read)
    first = r.run(task)
    assert first.error == "未找到「我的世界」，切换目录后将继续查找。"
    assert not first.meta["timed_out"] and r.app.memory.pending_open == "我的世界"
    assert [c.args[2:] for c in read.call_args_list] == [("winrt_roi", 1600)]
    r.backend.post.assert_not_called()
    monkeypatch.setattr(_win32, "inspect_foreground_window", foreground)
    r.title = "新加卷 (D:)"
    r.boxes = [ocr.OCRBox("我的世界", (-1300, -150, -1240, -110))]
    assert r.run("打开地盘").meta == {"status": "done", "steps": 2}
    assert not r.app.memory.pending_open and not r.messages
    assert [c.args[0].kind for c in r.backend.post.call_args_list].count("mouse_down") == 2


@pytest.mark.parametrize("state", ["uipi", "protected_shell", "stale", "stopped", "provider"])
def test_no_open_miss_for_unsafe_or_superseded_scan(monkeypatch, explorer_ocr, state):
    import asyncio

    r = explorer_ocr
    info = _win32.inspect_foreground_window()
    info.root_class_name = "Shell_TrayWnd" if state == "protected_shell" else "Chrome_WidgetWin_1"
    info.safe = state != "protected_shell"
    info.uipi_blocked = state == "uipi"
    monkeypatch.setattr(_win32, "inspect_foreground_window", lambda: info)

    def scan(*a, **kw):
        if state == "stale":
            r.app.memory.begin()
        if state == "stopped":
            r.switch.trigger("stop")
        if state == "provider":
            assert "mode" not in kw
        return ocr.OCRResult("timeout")

    monkeypatch.setattr(ocr, "search_text", scan)
    result = asyncio.run(r.app.run_screen_task("打开我的世界", live=True, killswitch=r.switch,
                                              provider_spec="chatgpt:" if state == "provider" else None))
    assert not result.ok and not r.app.memory.pending_open
    r.backend.post.assert_not_called()


def test_explorer_find_timeout_remembers_local_goal(explorer):
    explorer.observe.side_effect = TimeoutError
    assert explorer.run("找我的世界").meta["timed_out"]
    assert explorer.app.memory.pending_open == "我的世界"


@pytest.mark.parametrize("task,first", [("点击开始唤醒", "其他文字"), ("打开我的世界", "")])
def test_click_and_empty_open_keep_rapid(monkeypatch, explorer_ocr, task, first):
    info = _win32.inspect_foreground_window()
    info.root_class_name = "UnityWndClass"
    monkeypatch.setattr(_win32, "inspect_foreground_window", lambda: info)
    read = Mock(side_effect=[[ocr.OCRBox(first, (130, 90, 230, 120))] if first else [],
                             [],
                             [ocr.OCRBox(task[2:], (130, 90, 230, 120))]])
    monkeypatch.setattr(ocr, "_read_region", read)
    monkeypatch.setattr(_win32, "focus_window_at", lambda *a: 17)
    monkeypatch.setattr(_win32, "decide_click_count_at", lambda *a, **kw: SimpleNamespace(click_count=1, reason="test"))
    result = explorer_ocr.run(task)
    assert result.ok and result.meta["tier"] == "rapid_fast"
    assert [c.args[2] for c in read.call_args_list] == ["winrt_roi", "winrt_full", "rapid_fast"]
    assert not explorer_ocr.app.memory.pending_open


def test_hud_skips_transparent_chatgpt_noactivate_and_tooltip(monkeypatch):
    import os

    api = Mock()
    classes = {1: "Tk", 1510350: "Chrome_WidgetWin_1", 3: "Pet", 4: "tooltips_class32", 5: "CabinetWClass"}
    styles = {1510350: 0x002800A8, 3: 0x08000000, 4: 0, 5: 0}
    api.GetForegroundWindow.return_value = 1
    api.IsIconic.return_value = False
    api.IsWindowVisible.return_value = True
    api.GetAncestor.side_effect = lambda h, _: h
    api.GetClassNameW.side_effect = lambda h, buf, n: setattr(buf, "value", classes[h])
    api.GetWindowLongW.side_effect = lambda h, _: styles[h]
    api.GetWindowThreadProcessId.side_effect = lambda h, p: setattr(p._obj, "value", os.getpid() + h - 1)

    def bounds(h, p):
        p._obj.right, p._obj.bottom = 2560, 1600
        return True

    api.GetWindowRect.side_effect = bounds
    api.EnumWindows.side_effect = lambda cb, arg: all(cb(h, arg) for h in classes)
    monkeypatch.setattr(_win32, "ensure_dpi_aware", lambda: None)
    monkeypatch.setattr(_win32.ctypes, "WinDLL", lambda *a, **kw: api)
    monkeypatch.setattr(_win32, "_check_pid_uipi_blocked", lambda p: False)
    info, rect = _win32.inspect_ocr_target()
    assert info.safe and info.root_hwnd == 5 and rect == (0, 0, 2560, 1600)
    styles[1510350] = 0x00080008  # Interactive layered topmost browser.
    assert _win32.inspect_ocr_target()[0].root_hwnd == 1510350


def test_resume_383_boxes_icon_and_missing_character(explorer, monkeypatch):
    r = explorer
    r.title = "新加卷 (D:) - 文件资源管理器"
    r.rect = (11, 0, 2547, 1517)
    r.app.memory.record("打开我的世界", "open_miss", "我的世界")
    row = ocr.OCRBox("0我世界", (279, 994, 380, 1013), tier="winrt_roi", sub_spans=(
        (0, 1, (279, 994, 301, 1011)), (1, 2, (307, 994, 325, 1011)),
        (2, 3, (345, 995, 361, 1011)), (3, 4, (363, 995, 380, 1013))))
    r.boxes = [ocr.OCRBox("文件夹", (x, y, x + 65, y + 18))
               for y in range(110, 1400, 30) for x in range(600, 2400, 200)][:382] + [row]
    assert len(r.boxes) == 383
    assert not controller._explorer_matches(r, "我的世界")
    assert controller._explorer_matches(r, "我的世界", resume=True)[0].bbox == (307, 994, 380, 1013)
    monkeypatch.setattr("freefall.capture.displays.cursor_position", lambda: (343, 1003))
    assert r.run("进D盘").meta == {"status": "done", "steps": 2}
    assert r.observe.call_count == 1 and not r.app.memory.pending_open
    events = [c.args[0] for c in r.backend.post.call_args_list]
    assert all((e.x, e.y) == (343, 1003) for e in events)
    assert [e.kind for e in events].count("mouse_down") == 2


@pytest.mark.parametrize("raw", [True, False])
def test_native_explorer_icon_and_wide_pane(monkeypatch, raw):
    rect = (11, 0, 2547, 1517)
    capture = Mock()
    capture.grab_region.return_value = Image.new("RGB", (2536, 1517))
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda _: capture)
    monkeypatch.setattr(_win32, "_window_api", Mock())
    monkeypatch.setattr(_win32, "_class_name", lambda *a: "CabinetWClass")

    def recognize(img):
        assert img.size == (2536, 1517)
        return [ocr.OCRBox("亠", (268, 1000, 290, 1011)), ocr.OCRBox("我", (297, 995, 315, 1011)),
                ocr.OCRBox("的", (316, 995, 332, 1012)), ocr.OCRBox("世", (333, 995, 351, 1011)),
                ocr.OCRBox("界", (351, 996, 369, 1012)), ocr.OCRBox("我的世界", (70, 400, 150, 418))]

    monkeypatch.setattr(ocr, "_run_winrt_pass", recognize)
    boxes = ocr.observe_window_boxes(17, rect, use_prefetch=False, raw_words=raw)
    view = SimpleNamespace(rect=rect, boxes=boxes)
    matches = controller._explorer_matches(view, "我的世界", resume=True)
    assert [(b.text, b.bbox) for b in matches] == [("我的世界", (308, 995, 380, 1012))]
    boxes.append(ocr.OCRBox("我的世界", (310, 1030, 380, 1047)))
    assert len(controller._explorer_matches(view, "我的世界", resume=True)) > 1


@pytest.mark.parametrize("label", ["我的世界备份", "0我的世界备份", "0我世界备份", "我的世界.exe",
                                   "旧我的世界", "我的", "00我的世界", "A我的世界"])
def test_resume_does_not_fuzz_suffix_or_multiple_errors(label):
    assert not ocr.explorer_label_boxes([ocr.OCRBox(label, (0, 0, 120, 20))], "我的世界", allow_fuzzy=True)


@pytest.mark.parametrize("icon", ["0", "O", "□"])
def test_resume_icon_and_fuzzy_uniqueness(icon):
    view = SimpleNamespace(rect=(11, 0, 2547, 1517), boxes=[
        ocr.OCRBox(icon, (279, 994, 301, 1011)), ocr.OCRBox("我的世畀", (307, 994, 380, 1013))])
    assert controller._explorer_matches(view, "我的世界", resume=True)[0].bbox == (307, 994, 380, 1013)
    view.boxes.append(ocr.OCRBox("我的界", (80, 200, 145, 218)))
    assert not controller._explorer_matches(view, "我的世界", resume=True)
    exact = ocr.OCRBox("我的世界", (307, 1100, 380, 1118))
    view.boxes.append(exact)
    assert controller._explorer_matches(view, "我的世界", resume=True) == [exact]
    assert not ocr.explorer_label_boxes([ocr.OCRBox("世界", (0, 0, 36, 18))], "的世界", allow_fuzzy=True)


def test_resume_fuzzy_conflict_with_longer_name():
    rows = [ocr.OCRBox("我世界", (305, 200, 370, 218)),
            ocr.OCRBox("我的世界备份", (305, 230, 410, 248))]
    assert not ocr.explorer_label_boxes(rows, "我的世界", allow_fuzzy=True)


def test_raw_winrt_missing_character_gap():
    boxes = [ocr.OCRBox("0", (279, 994, 301, 1011)), ocr.OCRBox("我", (307, 994, 325, 1011)),
             ocr.OCRBox("世", (345, 995, 361, 1011)), ocr.OCRBox("界", (363, 995, 380, 1013))]
    assert [b.bbox for b in ocr.explorer_label_boxes(boxes, "我的世界", allow_fuzzy=True)] == [
        (307, 994, 380, 1013)]


def test_literal_find_in_terminal_is_read_only(monkeypatch, explorer_ocr):
    info = _win32.inspect_foreground_window()
    info.root_class_name = "CASCADIA_HOSTING_WINDOW_CLASS"
    monkeypatch.setattr(_win32, "inspect_foreground_window", lambda: info)
    monkeypatch.setattr(ocr, "_read_region", lambda *a: [ocr.OCRBox("我的世界", (150, 90, 220, 108))])
    result = explorer_ocr.run("找我的世界")
    assert result.ok and not explorer_ocr.app.memory.pending_open
    assert not explorer_ocr.messages
    explorer_ocr.backend.post.assert_not_called()


def test_explorer_find_rapid_only_on_empty(monkeypatch):
    capture = Mock()
    capture.grab_region.return_value = Image.new("RGB", (300, 200))
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda _: capture)
    read = Mock(side_effect=[[], [ocr.OCRBox("我的世界", (10, 20, 90, 40))]])
    monkeypatch.setattr(ocr, "_read_region", read)
    boxes = ocr.observe_window_boxes(17, (0, 0, 300, 200), use_prefetch=False, raw_words=True, rapid_fallback=True)
    assert [b.text for b in boxes] == ["我的世界"]
    assert [c.args[2] for c in read.call_args_list] == ["winrt_roi", "rapid_fast"]
