"""Offline Guide contracts. No desktop, input injection, network or real timers."""
import asyncio
import ctypes
import os
import queue
import sys
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from PIL import Image

from freefall import _win32, cli, config, guide_overlay as overlay, instant, win_app
from freefall.act import executor
from freefall.act.windows import WindowsBackend
from freefall.agents import controller, text_planner
from freefall.capture import ocr_win
from freefall.types import DisplayGeometry


@pytest.mark.parametrize("supported", [True, False])
def test_styles_and_exclusion(monkeypatch, supported):
    api = Mock()
    api.GetWindowLongW.return_value = 0x100
    if not supported:
        api.SetWindowDisplayAffinity.side_effect = OSError
    hwnd = 309
    try:
        style = overlay.apply_overlay_window_styles(hwnd, user32=api)
        assert style == 0x100 | 0x80000 | 0x20 | 0x8000000 | 8 | 128
        api.SetWindowLongW.assert_called_once_with(hwnd, -20, style)
        api.SetWindowPos.assert_called_once_with(hwnd, -1, 0, 0, 0, 0, 0x33)
        api.SetWindowDisplayAffinity.assert_called_once_with(hwnd, 0x11)
        assert _win32.is_overlay_window(None, hwnd)
        monkeypatch.setattr(ctypes, "WinDLL", Mock(return_value=api), raising=False)
        monkeypatch.setattr(ctypes, "WINFUNCTYPE", lambda *args: lambda fn: fn, raising=False)
        monkeypatch.setattr(_win32, "ensure_dpi_aware", Mock())
        monkeypatch.setattr(_win32, "is_process_elevated", lambda: False)
        monkeypatch.setattr(_win32, "_pid_elevated", lambda *a: False)
        for module in (_win32, controller):
            monkeypatch.setattr(module, "sys", NS(platform="win32"))
        api.GetForegroundWindow.return_value = api.WindowFromPoint.return_value = hwnd
        api.GetAncestor.return_value = hwnd
        api.IsIconic.return_value = False
        api.GetWindowTextLengthW.return_value = 5
        api.EnumWindows.side_effect = lambda cb, arg: cb(hwnd, arg)
        api.GetWindowThreadProcessId.side_effect = lambda h, p: setattr(p._obj, "value", 99999)
        assert _win32._active_target_window() is None
        assert controller.list_visible_windows() == []
        assert _win32.inspect_window_at(3, 4)["overlay"]
        assert _win32.focus_window_at(3, 4) == 0
        api.SetForegroundWindow.assert_not_called()
        api.SetFocus.assert_not_called()
        api.GetWindowRect.assert_not_called()
    finally:
        overlay.unregister_overlay_hwnd(hwnd)
    assert not overlay.is_guide_overlay_hwnd(hwnd)


@pytest.mark.parametrize("scale", [1, 1.25, 1.5, 2])
@pytest.mark.parametrize("x,y", [(-1920, -200), (-90, 400), (-1000, 820)])
def test_geometry(scale, x, y):
    box = (x, y, x+90, y+30)
    g = overlay.compute_overlay_geometry(box, display_rect=(-1920, -200, 0, 880), dpi_scale=scale)
    assert -1920 <= g.win_x < g.win_x + g.win_w <= 0
    assert -200 <= g.win_y < g.win_y + g.win_h <= 880
    assert tuple(a+b for a, b in zip(g.box_rect, (g.win_x, g.win_y)*2)) == box
    assert g.label_above == (y != -200)
    l, t, r, b = g.label_rect
    assert 0 <= l < r <= g.win_w and 0 <= t < b <= g.win_h
    assert b-t == round(34*scale) and r-l == round(160*scale)
    assert (g.border_px, g.font_px) == (round(3*scale), round(11*scale))


def test_reuse_timeout_and_escape(monkeypatch):
    backend = Mock(hwnd=471, display_rect=None)
    factory = Mock(side_effect=lambda seconds, callback: Mock(expire=callback))
    guide = overlay.GuideOverlay(backend=backend, timer_factory=factory)
    ann = overlay.GuideAnnotation((0, 10, 120, 50), "点击「设置」")
    guide.show(ann)
    assert factory.call_args.args[0] == 4
    stale = factory.call_args.args[1]
    guide.show(ann)
    stale()
    assert guide.visible and guide.current == ann and backend.show.call_count == 2
    factory.call_args.args[1]()
    assert not guide.visible and guide.current is None
    app = win_app.FreefallWindowsApp.__new__(win_app.FreefallWindowsApp)
    app.guide_overlay, app._guide_generation = guide, 0
    app.prompt_entry = Mock()
    app.prompt_entry.get.return_value = ""
    guide.show(ann)
    app._submit()
    assert not guide.visible
    app.root, app.ui_queue, app._voice_monitor = Mock(), queue.Queue(), None
    app.ui_queue.put(("guide_show", ann))
    monkeypatch.setattr(win_app, "sys", NS(platform="win32"))
    monkeypatch.setattr(ctypes, "windll", NS(user32=NS(GetAsyncKeyState=lambda key: 0x8000)), raising=False)
    app._poll_queue()
    assert not guide.visible and backend.hide.call_count == 4
    guide.destroy()
    guide.destroy()
    backend.destroy.assert_called_once()
    assert not overlay.is_guide_overlay_hwnd(471)


def test_config(tmp_path, monkeypatch):
    path = tmp_path / "freefall.toml"
    monkeypatch.setattr(config, "CWD_CONFIG", path)
    monkeypatch.setattr(config, "CONFIG_PATHS", [path])
    monkeypatch.delenv("FREEFALL_MODE", raising=False)
    path.write_text('mode = "Guide"', encoding="utf-8")
    assert config.load_config().mode == "guide"
    path.write_text('mode = "LIVE"', encoding="utf-8")
    assert config.load_config().mode == "act"
    assert config.load_config(path).mode == "live"
    monkeypatch.setenv("FREEFALL_MODE", "guide")
    assert config.load_config().mode == "guide"
    for overrides in ({"mode": "bad"}, {"guide_duration_s": 0}, {"guide_duration_s": -1}):
        with pytest.raises(ValueError):
            config.load_config(overrides=overrides)


def test_cli(monkeypatch):
    parse = cli.build_parser().parse_args
    assert parse(["run", "--guide"]).guide
    with pytest.raises(SystemExit) as err:
        parse(["run", "--guide", "--live"])
    assert err.value.code == 2
    main = Mock(return_value=0)
    monkeypatch.setattr(win_app, "main", main)
    assert cli.main(["win", "--guide"]) == 0
    main.assert_called_once_with(workspace=None, guide=True)
    dispatch = Mock(return_value=controller.AgentResult("screen", True))
    monkeypatch.setattr(controller.TriAgentController, "dispatch", dispatch)
    args = ["dispatch", "screen", "确认", "--guide"]
    assert cli.main(args + ["--live"]) == 2
    dispatch.assert_not_called()
    assert cli.main(args) == 0
    assert dispatch.call_args.kwargs["guide"]
    monkeypatch.setenv("FREEFALL_MODE", "guide")
    assert cli.main(["dispatch", "screen", "设置", "--live"]) == 2
    assert cli.main(["run", "--live"]) == 2
    dispatch.assert_called_once()


@pytest.mark.parametrize("phrase,label", [
    ("指给我看设置", "设置"), ("引导我点确认", "确认"), ("引导我打开浏览器", "浏览器"),
    ("帮我指一下「下载」按钮", "下载"), ("引导我右键设置", "设置"), ("教我双击下载", "下载"),
    ("开启引导模式", "on"), ("关闭引导模式", "off"), ("恢复操控模式", "off"),
])
def test_voice(phrase, label):
    intent = instant.match(phrase)
    assert intent.kind == ("guide_mode" if label in {"on", "off"} else "guide_target")
    assert intent.text == label
    assert (intent.count == 2) == ("双击" in phrase)
    assert intent.smart_double == ("打开" in phrase)
    assert (intent.button == "right") == ("右键" in phrase)
    assert instant.is_complete_fast_command(phrase)


@pytest.mark.parametrize("phrase", ["指给我看", "引导我点", "引导我点击", "带我点", "教我点"])
def test_pending(phrase):
    assert instant.match(phrase) is None
    assert instant.is_pending_verb_prefix(phrase)
    assert not instant.is_complete_fast_command(phrase)


def test_guard(monkeypatch):
    backend = WindowsBackend(guide_mode=True)
    backend._user32 = Mock()
    for fn, args in [(backend._dispatch, ([],)), (backend.post, (None,)), (backend.safe_back, ())]:
        with pytest.raises(PermissionError, match="guide_mode"):
            fn(*args)
    backend._user32.SendInput.assert_not_called()
    plan = Mock()
    monkeypatch.setattr(executor, "plan_events", plan)
    mouse = Mock()
    runner = executor.Executor(mouse, Mock(), live=True, guide_mode=True)
    for verb in "open type click press double move scroll drag hold release".split():
        res = asyncio.run(runner.execute(NS(verb=verb), None))
        assert not res.injected and res.error.startswith("guide_mode:")
    assert runner.release_all() == []
    plan.assert_not_called()
    mouse.post.assert_not_called()


@pytest.fixture
def screen(monkeypatch):
    forbidden = Mock(side_effect=AssertionError("physical input"))
    for obj, names in [
        (WindowsBackend, "post safe_back _dispatch"),
        (controller, "_post_click _open_drive _open_shortcut open_windows_target"),
        (_win32, "execute_window_action send_window_hotkey focus_window_at"),
        (text_planner, "act"), (os, "startfile"), (controller.subprocess, "Popen"),
    ]:
        for name in names.split():
            monkeypatch.setattr(obj, name, forbidden, raising=False)
    monkeypatch.setattr(instant, "sys", NS(platform="win32"))
    info = NS(hwnd=7, root_hwnd=7, pid=os.getpid() + 1, safe=True, uipi_blocked=False)
    monkeypatch.setattr(_win32, "_check_pid_uipi_blocked", lambda pid: False)
    monkeypatch.setattr(_win32, "inspect_foreground_window", lambda: info)
    monkeypatch.setattr(_win32, "get_active_target_window_rect", lambda: (-950, 100, -100, 600))
    display = DisplayGeometry(1, -1000, 80, 1000, 600, 1.5, True)
    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda index: display)
    capture = Mock()
    capture.grab.return_value = Image.new("RGB", (500, 300))
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda name: capture)
    hit = ocr_win.OCRMatch("设置", "设置", 1, 100, 50, 60, 20)
    monkeypatch.setattr(ocr_win, "take_prefetched_match", Mock(return_value=(hit, (500, 300))))
    monkeypatch.setattr("freefall.capture.desktop_uia.find_desktop_icon", lambda *a, **kw: None)
    yield controller.TriAgentController(config.Config(guide_duration_s=3.5))
    forbidden.assert_not_called()


@pytest.mark.parametrize("task", ["单击", "双击", "右键", "最小化", "返回", "下滑", "输入你好", "打开D盘", "安全返回"])
def test_block(screen, task):
    result = screen.dispatch("screen", task, guide=True, live=True)
    assert result.ok and result.channel == "guide-only"
    assert result.meta == {"guide": True, "acted": False, "blocked_by_guide": True}


@pytest.mark.parametrize("task,verb", [
    ("指给我看设置", "点击"), ("引导我右键设置", "右键点击"), ("带我双击设置", "双击"),
    ("设置", "点击"), ("点击设置", "点击"), ("打开设置", "双击"),
])
def test_target(screen, task, verb):
    callback = Mock()
    if instant.match(task) is None or instant.match(task).kind != "guide_target":
        screen.config.mode = "guide"
    result = screen.dispatch("auto", task, live=True, on_guide=callback)
    assert result.ok and result.channel == "guide-overlay" and not result.meta["acted"]
    ann = callback.call_args.args[0]
    assert ann.bbox == result.meta["bbox"] == (-860, 160, -740, 200)
    assert ann.duration_s == 3.5 and ann.hint == verb + "「设置」"
    assert result.output == f"[引导] {ann.hint} @ (-800, 180)"


@pytest.mark.parametrize("status", ["ambiguous", "timeout", "miss", "hit"])
def test_roi(screen, monkeypatch, status):
    hit = ocr_win.take_prefetched_match.return_value[0]
    ocr_win.take_prefetched_match.return_value = None
    search = Mock(return_value=NS(status=status, match=hit if status == "hit" else None))
    monkeypatch.setattr(ocr_win, "search_text", search)
    monkeypatch.setattr(controller, "OCR_RESCAN_MAX_RETRIES", 0)
    callback = Mock()
    result = screen.dispatch("screen", "指给我看设置", live=True, on_guide=callback)
    assert result.ok == (status == "hit") == callback.called
    assert not result.meta["acted"]
    assert search.call_args.kwargs["focus_rect"] is not None
    if not result.ok:
        assert result.meta["status"] == status and result.error


def test_mode_and_chain(screen):
    for task, state in [("开启引导模式", "on"), ("退出引导模式", "off")]:
        res = screen.dispatch("auto", task, live=True)
        assert res.channel == "guide-mode" and res.meta["guide_mode"] == state
        assert not res.meta["acted"]
    callback = Mock()
    result = screen.dispatch("screen", "指给我看设置，然后点击设置", live=True, on_guide=callback)
    assert result.ok and callback.call_count == 2 and not result.meta["acted"]


@pytest.mark.parametrize("task", ["关弹窗", "点空白", "点击任意区域"])
def test_popup(screen, monkeypatch, task):
    monkeypatch.setitem(sys.modules, "freefall.capture.displays_win",
                        NS(popup_client_rect=lambda hwnd: (0, 0, 1200, 900)))
    bbox = (90, 90, 110, 110)
    monkeypatch.setattr(controller, "_popup_target", lambda *args: ((100, 100), {"bbox": bbox}))
    callback = Mock()
    result = screen.dispatch("screen", task, guide=True, live=True, on_guide=callback)
    assert result.ok and not result.meta["acted"]
    expected = bbox if task == "关弹窗" else (576, 696, 624, 744) if task == "点击任意区域" else (76, 76, 124, 124)
    assert callback.call_args.args[0].bbox == expected


def test_text_read_only(screen, monkeypatch):
    box = NS(text="设置", bbox=(1, 2, 50, 40))
    monkeypatch.setattr(text_planner, "api_key", lambda: "fake")
    monkeypatch.setattr(text_planner, "observe", Mock(return_value=NS(title="app", boxes=[box])))
    monkeypatch.setattr(text_planner, "request", Mock(return_value="fake"))
    monkeypatch.setattr(text_planner, "parse_action", lambda *a: {"action": "click_id", "id": 1})
    result = screen.dispatch("screen", "设置在哪里", guide=True, live=True)
    assert result.ok and result.meta["bbox"] == box.bbox and not result.meta["acted"]


def test_tk_backend_reuses_native_window(monkeypatch):
    tk, root, api = Mock(), Mock(), Mock()
    monkeypatch.setitem(sys.modules, "tkinter", tk)
    monkeypatch.setattr(overlay, "sys", NS(platform="win32"))
    monkeypatch.setattr(ctypes, "windll", NS(user32=api), raising=False)
    monkeypatch.setattr(overlay, "_monitor", lambda x, y: 9)
    monkeypatch.setattr(overlay, "get_dpi_scale_for_point", lambda x, y: 1.5)
    api.GetAncestor.return_value = 602
    api.GetWindowLongW.return_value = 0
    api.GetMonitorInfoW.return_value = False
    layer = overlay.GuideOverlay(root)
    try:
        for x in (-1000, -500):
            g = layer.show(overlay.GuideAnnotation((x, 120, x+80, 150), "点击「设置」"))
            api.SetWindowPos.assert_called_with(602, -1, g.win_x, g.win_y, g.win_w, g.win_h, 0x50)
        tk.Toplevel.assert_called_once_with(root)
        tk.Canvas.assert_called_once()
        assert tk.Canvas.return_value.create_text.call_count == 2
        assert root.after.call_args.args[0] == 4000
        root.after_cancel.assert_called_once()
        tk.Toplevel.return_value.focus_force.assert_not_called()
        api.SetForegroundWindow.assert_not_called()
    finally:
        layer.destroy()
    tk.Toplevel.return_value.destroy.assert_called_once()
    assert not overlay.is_guide_overlay_hwnd(602)


def test_clear_ignores_cancel_error_and_rejects_offscreen_crop():
    backend = Mock(hwnd=707, display_rect=None)
    bad_timer = Mock()
    bad_timer.cancel.side_effect = RuntimeError("root destroyed")
    guide = overlay.GuideOverlay(backend=backend, timer_factory=lambda _s, _cb: bad_timer)
    try:
        guide.show(overlay.GuideAnnotation((10, 20, 100, 60), "点击「确定」"))
        guide.clear()
        assert not guide.visible and guide.current is None and guide._cancel is None
        with pytest.raises(ValueError, match="outside display"):
            overlay.compute_overlay_geometry((5000, 5000, 5100, 5050), display_rect=(0, 0, 1920, 1080))
    finally:
        guide.destroy()


@pytest.mark.parametrize("phrase,label", [
    ("只给我看看明日", "明日"),
    ("指给我看看明日方舟", "明日方舟"),
    ("只给我看 明日方舟", "明日方舟"),
    ("指给我看一下明日方舟", "明日方舟"),
    ("请只给我看看明日", "明日"),
    ("给我指明日方舟", "明日方舟"),
    ("给我指一下「明日方舟」", "明日方舟"),
    ("帮我指明日方舟", "明日方舟"),
    ("帮我指一下那个设置按钮", "设置"),
    ("引导我看设置", "设置"),
    ("引导我看看设置", "设置"),
    ("指一下明日方舟", "明日方舟"),
])
def test_guide_homophone_and_colloquial_variants(phrase, label):
    intent = instant.match(phrase)
    assert intent is not None and intent.kind == "guide_target" and intent.text == label
    assert instant.is_complete_fast_command(phrase)


def test_guide_variants_do_not_hijack_normal_actions():
    open_intent = instant.match("打开明日方舟")
    assert open_intent is not None and open_intent.kind == "open" and open_intent.text == "明日方舟"
    find_intent = instant.match("查找")
    assert find_intent is not None and find_intent.kind == "press"
    for non_guide in ("指南", "指令", "指针", "给我看看屏幕", "只需要设置"):
        got = instant.match(non_guide)
        assert got is None or got.kind != "guide_target"


@pytest.mark.parametrize("phrase", [
    "只给我看", "只给我看看", "指给我看看", "指给我看一下", "只给我看一下",
    "给我指", "给我指一下", "帮我指", "帮我指一下", "引导我看", "引导我看看", "指一下", "请只给我看看",
])
def test_guide_homophone_pending_prefixes(phrase):
    assert instant.match(phrase) is None
    assert instant.is_pending_verb_prefix(phrase)
    assert instant.defer_preview(phrase)
    assert not instant.is_complete_fast_command(phrase)


@pytest.mark.parametrize("has_underlying", [True, False])
def test_guide_skips_own_tk_foreground_and_clamps_roi(screen, monkeypatch, has_underlying):
    ocr_win.take_prefetched_match.return_value = None
    display = DisplayGeometry(1, 0, 0, 2560, 1600, 1.0, True)
    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda index: display)
    capture = Mock()
    capture.grab.return_value = Image.new("RGB", (2560, 1600))
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda name: capture)
    own_tk = _win32.ForegroundWindowInfo(90, 90, "TkTopLevel", "TkTopLevel", os.getpid(), "Freefall", False, "self_process")
    app_info = _win32.ForegroundWindowInfo(202, 202, "UnityWndClass", "UnityWndClass", os.getpid() + 100, "Arknights", False, None)
    monkeypatch.setattr(_win32, "inspect_foreground_window", lambda: own_tk)
    monkeypatch.setattr(
        _win32, "inspect_ocr_target",
        (lambda: (app_info, (-8, -10, 1200, 1643))) if has_underlying else (lambda: None),
    )
    hit = ocr_win.OCRMatch("明日", "明日", 1.0, 500, 300, 80, 30)
    search = Mock(return_value=NS(status="hit", match=hit))
    monkeypatch.setattr(ocr_win, "search_text", search)
    callback = Mock()
    result = screen.dispatch("screen", "只给我看看明日", guide=True, live=True, on_guide=callback)
    if has_underlying:
        assert result.ok and callback.called and not result.meta["acted"]
        kwargs = search.call_args.kwargs
        assert kwargs["hwnd"] == 202
        assert kwargs["focus_rect"] == (0.0, 0.0, 1200.0, 1600.0)
    else:
        assert not result.ok and result.meta["status"] == "unknown_integrity"
        assert result.meta["blocked"] is True and result.meta["ocr"] is False
        capture.grab.assert_not_called()
        search.assert_not_called()
        callback.assert_not_called()


def test_active_target_window_skips_own_pid_tk_and_falls_back(monkeypatch):
    api = Mock()
    my_pid = os.getpid()
    own_tk, app_hwnd = 101, 202
    pids = {own_tk: my_pid, app_hwnd: my_pid + 50}
    classes = {own_tk: "TkTopLevel", app_hwnd: "CabinetWClass"}
    rects = {own_tk: (100, 100, 700, 600), app_hwnd: (-8, -8, 1280, 1643)}
    api.GetForegroundWindow.return_value = own_tk
    api.GetAncestor.side_effect = lambda h, _: h
    api.IsWindowVisible.return_value = True
    api.IsIconic.return_value = False
    api.GetWindowLongW.return_value = 0

    def get_pid(h, ptr):
        ptr._obj.value = pids.get(int(h), 0)
        return 1

    def get_cls(h, buf, _n):
        buf.value = classes.get(int(h), "")
        return len(buf.value)

    def get_rect(h, ptr):
        l, t, r, b = rects[int(h)]
        ptr._obj.left, ptr._obj.top, ptr._obj.right, ptr._obj.bottom = l, t, r, b
        return 1

    api.GetWindowThreadProcessId.side_effect = get_pid
    api.GetClassNameW.side_effect = get_cls
    api.GetWindowRect.side_effect = get_rect
    api.EnumWindows.side_effect = lambda cb, lp: (cb(own_tk, lp) and cb(app_hwnd, lp))
    monkeypatch.setattr(_win32, "sys", NS(platform="win32"))
    monkeypatch.setattr(_win32, "ensure_dpi_aware", Mock())
    monkeypatch.setattr(ctypes, "WinDLL", Mock(return_value=api), raising=False)
    monkeypatch.setattr(ctypes, "WINFUNCTYPE", lambda *a: lambda fn: fn, raising=False)

    assert _win32._active_target_window() == (app_hwnd, (-8, -8, 1280, 1643))

    api.EnumWindows.side_effect = lambda cb, lp: cb(own_tk, lp)
    assert _win32._active_target_window() is None


def test_image_rect_and_ocr_roi_clamp_bounds(monkeypatch):
    display = DisplayGeometry(1, 0, 0, 2560, 1600, 1.0, True)
    assert ocr_win.image_rect((-8, -12, 2568, 1643), display, (2560, 1600)) == (0.0, 0.0, 2560.0, 1600.0)
    assert ocr_win.image_rect((2000, 1500, 2600, 1643), display, (2560, 1600)) == (2000.0, 1500.0, 2560.0, 1600.0)
    assert ocr_win.image_rect((2700, 1700, 3000, 2000), display, (2560, 1600)) is None
    assert ocr_win.image_rect((-500, -400, -10, -20), display, (2560, 1600)) is None

    monkeypatch.setattr(ocr_win, "sys", NS(platform="win32"))
    monkeypatch.setattr(ocr_win, "_OCR_CACHE", ocr_win.OCRFrameCache())
    seen_rois = []

    def fake_read(region, roi, tier, limit):
        seen_rois.append((region.size, roi))
        return [ocr_win.OCRBox("明日", (10, 10, 60, 30))]

    monkeypatch.setattr(ocr_win, "_read_region", fake_read)
    img = Image.new("RGB", (320, 180))
    res = ocr_win.search_text(img, "明日", focus_rect=(-10, -5, 400, 240))
    assert res.status == "ok" and seen_rois == [((320, 180), (0, 0, 320, 180))]

    own_tk = _win32.ForegroundWindowInfo(90, 90, "TkTopLevel", "TkTopLevel", os.getpid(), "Freefall", False, "self_process")
    app_info = _win32.ForegroundWindowInfo(303, 303, "Chrome_WidgetWin_1", "Chrome_WidgetWin_1", os.getpid() + 10, "App", False, None)
    monkeypatch.setattr(_win32, "inspect_foreground_window", lambda: own_tk)
    monkeypatch.setattr(_win32, "inspect_ocr_target", lambda: (app_info, (0, 0, 1200, 900)))
    assert ocr_win._foreground() == (303, (0, 0, 1200, 900))


def test_winrt_full_runs_before_rapidocr_and_hits_in_guide_mode(monkeypatch):
    monkeypatch.setattr(ocr_win, "sys", NS(platform="win32"))
    monkeypatch.setattr(ocr_win, "_OCR_CACHE", ocr_win.OCRFrameCache())
    calls = []

    def fake_read(region, roi, tier, limit):
        calls.append((tier, roi))
        if tier == "winrt_roi":
            return [ocr_win.OCRBox("无关文字", (760, 1280, 900, 1320))]
        if tier == "winrt_full":
            return [ocr_win.OCRBox("此电脑", (40, 60, 120, 90))]
        raise AssertionError(f"RapidOCR should not run before full-screen WinRT: {tier}")

    monkeypatch.setattr(ocr_win, "_read_region", fake_read)
    img = Image.new("RGB", (2560, 1600))
    res = ocr_win.search_text(img, "此电脑", focus_rect=(746, 1270, 2070, 1600), mode="guide")
    assert res.status == "ok" and res.match is not None and res.match.tier == "winrt_full"
    assert calls == [("winrt_roi", (746, 1270, 2070, 1600)), ("winrt_full", (0, 0, 2560, 1600))]


def test_rapidocr_skipped_when_budget_too_tight_after_winrt(monkeypatch):
    monkeypatch.setattr(ocr_win, "sys", NS(platform="win32"))
    monkeypatch.setattr(ocr_win, "_OCR_CACHE", ocr_win.OCRFrameCache())
    tiers = []

    def fake_read(region, roi, tier, limit):
        tiers.append(tier)
        return []

    monkeypatch.setattr(ocr_win, "_read_region", fake_read)
    img = Image.new("RGB", (640, 480))
    res = ocr_win.search_text(img, "此电脑", focus_rect=(100, 100, 400, 300), timeout_s=0.20, mode="guide")
    assert res.status == "empty"
    assert tiers == ["winrt_roi", "winrt_full"]

    # If WinRT itself fails, rapid_fast fallback still gets a chance while budget > 0.
    tiers.clear()
    monkeypatch.setattr(ocr_win, "_OCR_CACHE", ocr_win.OCRFrameCache())

    def winrt_broken(region, roi, tier, limit):
        tiers.append(tier)
        if tier.startswith("winrt"):
            raise RuntimeError("winrt unavailable")
        return [ocr_win.OCRBox("此电脑", (120, 120, 200, 150))]

    monkeypatch.setattr(ocr_win, "_read_region", winrt_broken)
    res2 = ocr_win.search_text(img, "此电脑", focus_rect=(100, 100, 400, 300), timeout_s=0.20, mode="guide")
    assert res2.status == "ok" and res2.match is not None and res2.match.tier == "rapid_fast"
    assert tiers == ["winrt_roi", "winrt_full", "rapid_fast"]


def test_active_target_filters_toolwindow_transparent_tiny_and_disabled(monkeypatch):
    api = Mock()
    my_pid = os.getpid()
    windows = [
        (10, my_pid, "TkTopLevel", 0, 0, (746, 1270, 2070, 1600), 10, 0),
        (20, my_pid + 1, "ThunderRT5Form", 0x00000080, 0, (746, 1270, 2070, 1600), 8, 0),  # WS_EX_TOOLWINDOW
        (30, my_pid + 2, "WidgetClass", 0x00000020, 0, (100, 100, 900, 700), 6, 0),       # WS_EX_TRANSPARENT
        (40, my_pid + 3, "TinyBar", 0, 0, (100, 100, 300, 220), 5, 0),                     # < 240x160 (200x120)
        (50, my_pid + 4, "DisabledGadget", 0, 0x08000000, (100, 100, 900, 700), 5, 0),     # WS_DISABLED
        (60, my_pid + 5, "UntitledTopmost", 0x00000008, 0, (100, 100, 900, 700), 0, 0),    # untitled non-fullscreen TOPMOST
        (70, my_pid + 6, "Chrome_WidgetWin_1", 0, 0, (50, 40, 1650, 1040), 12, 0),         # real app
    ]
    by_hwnd = {row[0]: row for row in windows}
    api.GetForegroundWindow.return_value = 10
    api.GetAncestor.side_effect = lambda h, _: h
    api.IsWindowVisible.return_value = True
    api.IsIconic.return_value = False
    api.GetWindow.side_effect = lambda h, cmd: by_hwnd[int(h)][7]
    api.GetWindowTextLengthW.side_effect = lambda h: by_hwnd[int(h)][6]
    api.GetWindowLongW.side_effect = lambda h, idx: by_hwnd[int(h)][3] if idx == -20 else by_hwnd[int(h)][4]

    def get_pid(h, ptr):
        ptr._obj.value = by_hwnd[int(h)][1]
        return 1

    def get_cls(h, buf, _n):
        buf.value = by_hwnd[int(h)][2]
        return len(buf.value)

    def get_rect(h, ptr):
        l, t, r, b = by_hwnd[int(h)][5]
        ptr._obj.left, ptr._obj.top, ptr._obj.right, ptr._obj.bottom = l, t, r, b
        return 1

    api.GetWindowThreadProcessId.side_effect = get_pid
    api.GetClassNameW.side_effect = get_cls
    api.GetWindowRect.side_effect = get_rect
    api.EnumWindows.side_effect = lambda cb, lp: all(cb(row[0], lp) for row in windows)
    monkeypatch.setattr(_win32, "sys", NS(platform="win32"))
    monkeypatch.setattr(_win32, "ensure_dpi_aware", Mock())
    monkeypatch.setattr(_win32, "_is_cloaked_window", lambda hwnd, *_a: False)
    monkeypatch.setattr(ctypes, "WinDLL", Mock(return_value=api), raising=False)
    monkeypatch.setattr(ctypes, "WINFUNCTYPE", lambda *a: lambda fn: fn, raising=False)

    assert _win32._active_target_window() == (70, (50, 40, 1650, 1040))

    # Fullscreen untitled Unity game with WS_EX_TOPMOST must NOT be falsely excluded.
    by_hwnd[80] = (80, my_pid + 7, "UnityWndClass", 0x00000008, 0, (0, 0, 2560, 1600), 0, 0)
    api.EnumWindows.side_effect = lambda cb, lp: all(cb(h, lp) for h in (10, 20, 80))
    assert _win32._active_target_window() == (80, (0, 0, 2560, 1600))

    # Without the real app (only own Tk + tool/floating widgets), fall back to full screen (None).
    api.EnumWindows.side_effect = lambda cb, lp: all(cb(row[0], lp) for row in windows[:-1])
    assert _win32._active_target_window() is None


def test_behind_hud_never_reuses_exclude_rect_as_focus_roi(screen, monkeypatch):
    ocr_win.take_prefetched_match.return_value = None
    display = DisplayGeometry(1, 0, 0, 2560, 1600, 1.0, True)
    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda index: display)
    capture = Mock()
    capture.grab.return_value = Image.new("RGB", (2560, 1600))
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda name: capture)
    own_tk = _win32.ForegroundWindowInfo(90, 90, "TkTopLevel", "TkTopLevel", os.getpid(), "Freefall", False, "self_process")
    stale_widget = _win32.ForegroundWindowInfo(67796, 67796, "ThunderRT5Form", "ThunderRT5Form", os.getpid() + 2, "", False, None)
    hud_rect = (746, 1270, 2070, 1600)
    monkeypatch.setattr(_win32, "inspect_foreground_window", lambda: own_tk)
    monkeypatch.setattr(_win32, "inspect_ocr_target", lambda: (stale_widget, hud_rect))
    hit = ocr_win.OCRMatch("此电脑", "此电脑", 1.0, 80, 80, 60, 20)
    search = Mock(return_value=NS(status="hit", match=hit))
    monkeypatch.setattr(ocr_win, "search_text", search)
    callback = Mock()
    res = asyncio.run(screen.run_screen_task(
        "只给我看此电脑", live=False, guide=True, on_guide=callback, exclude_rect=hud_rect,
    ))
    assert res.ok and callback.called
    assert search.call_args.kwargs["focus_rect"] is None
    assert search.call_args.kwargs["mode"] == "guide"


@pytest.mark.parametrize("phrase,label", [
    ("给我看看此电脑", "此电脑"),
    ("给我看此电脑", "此电脑"),
    ("给我看一下设置", "设置"),
    ("点给我看此电脑", "此电脑"),
    ("点给我看设置", "设置"),
    ("点给我看看明日方舟", "明日方舟"),
    ("点给我看一下回收站", "回收站"),
    ("帮我看设置", "设置"),
    ("帮我看看此电脑", "此电脑"),
    ("帮我看一下回收站", "回收站"),
    ("请给我看看此电脑", "此电脑"),
])
def test_give_me_look_and_dian_gei_wo_kan_match_guide_target(phrase, label):
    intent = instant.match(phrase)
    assert intent is not None and intent.kind == "guide_target" and intent.text == label
    assert instant.is_complete_fast_command(phrase)


@pytest.mark.parametrize("phrase", [
    "给我看看屏幕",
    "给我看屏幕",
    "给我看看这个页面",
    "给我看这个页面",
    "帮我看看当前页面有什么报错",
    "帮我看一下网页",
    "给我看看画面内容",
    "点给我看看屏幕",
    "点给我看看这个页面",
])
def test_fullscreen_analysis_phrases_not_hijacked_by_guide_prefix(phrase):
    assert instant.match(phrase) is None
    assert not instant.is_pending_verb_prefix(phrase)
    assert not instant.is_complete_fast_command(phrase)


@pytest.mark.parametrize("phrase", [
    "点给我看", "点给我看看", "点给我看一下",
    "给我看", "给我看看", "给我看一下", "给我看看这个",
    "帮我看", "帮我看看", "帮我看一下",
])
def test_give_me_look_bare_prefixes_pending_and_deferred(phrase):
    assert instant.match(phrase) is None
    assert instant.is_pending_verb_prefix(phrase)
    assert instant.defer_preview(phrase)
    assert not instant.is_complete_fast_command(phrase)


@pytest.mark.parametrize("phrase", ["给我看看此电脑", "点给我看此电脑"])
def test_give_me_look_routes_to_guide_fast_lane_without_slow_planner(screen, monkeypatch, phrase):
    from freefall.capture import desktop_uia

    ocr_win.take_prefetched_match.return_value = None
    display = DisplayGeometry(1, 0, 0, 2560, 1600, 1.0, True)
    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda index: display)
    own_tk = _win32.ForegroundWindowInfo(90, 90, "TkTopLevel", "TkTopLevel", os.getpid(), "Freefall", False, "self_process")
    monkeypatch.setattr(_win32, "inspect_foreground_window", lambda: own_tk)
    monkeypatch.setattr(_win32, "inspect_ocr_target", lambda: None)
    uia_match = desktop_uia.DesktopIconMatch("此电脑", "此电脑", (4, 8, 112, 108), 1.0, "exact", 12.0)
    monkeypatch.setattr(desktop_uia, "find_desktop_icon", Mock(return_value=uia_match))
    slow_req = Mock(side_effect=AssertionError("should not fall back to slow planner"))
    monkeypatch.setattr(text_planner, "request", slow_req)
    callback = Mock()

    result = screen.dispatch("screen", phrase, live=True, on_guide=callback)
    assert result.ok and result.channel == "guide-overlay" and not result.meta["acted"]
    assert callback.call_args.args[0].bbox == (4, 8, 112, 108)
    assert result.meta["tier"] == "desktop_uia"
    slow_req.assert_not_called()

