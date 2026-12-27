"""Offline tests. Fake HTTP transport, foreground, OCR, hooks and input."""
import json
import os
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from PIL import Image

from freefall import _win32
from freefall.act.interrupt import ESC_KEYCODE, UserInputMonitor
from freefall.agents import controller, text_planner as planner
from freefall.agents.session_memory import SessionMemory
from freefall.capture import ocr_win as ocr
from freefall.config import Config
from freefall.safety import KillSwitch
from freefall.types import DisplayGeometry


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("FREEFALL_SLOW_API_KEY", "mock-token-only")
    monkeypatch.setenv("FREEFALL_SLOW_BASE_URL", "https://planner.invalid/v1")
    monkeypatch.setenv("FREEFALL_SLOW_MODEL", "mock-text")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: pytest.fail("unexpected HTTP"))
    monkeypatch.setattr("freefall.providers.get_provider", lambda *a: pytest.fail("vision fallback"))


def test_sliding_window_and_expiry():
    now = [0.0]
    memory = SessionMemory(clock=lambda: now[0])
    for i in range(5):
        now[0] = i
        memory.record(str(i), "act", "目标", "窗口")
    assert [t.utterance for t in memory.snapshot()] == ["2", "3", "4"]
    now[0] = 62
    assert [t.utterance for t in memory.snapshot()] == ["3", "4"]
    now[0] = 64
    assert memory.snapshot() == () and memory.active_goal == ""
    token = memory.begin()
    memory.clear()
    memory.record("晚到", "act", "旧任务", epoch=token)
    assert not memory.snapshot()


@pytest.fixture
def rig(monkeypatch):
    app = controller.TriAgentController(Config())
    r = SimpleNamespace(app=app, backend=Mock(), messages=[], replies=[], switch=KillSwitch(),
                        title="资源管理器", rect=(-1600, -300, -200, 600), hwnd=17, hooks=[],
                        boxes=[ocr.OCRBox("搜索", (-1300, -150, -1240, -110))])

    def post(url, **kw):
        r.messages.append((url, kw))
        reply = r.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        content = reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)
        return httpx.Response(200, request=httpx.Request("POST", url),
                              json={"choices": [{"message": {"content": content}}]})

    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(_win32, "inspect_foreground_window", lambda: SimpleNamespace(
        hwnd=r.hwnd, root_hwnd=r.hwnd, pid=os.getpid() + 1, title=r.title, root_class_name="CabinetWClass",
        safe=True, uipi_blocked=False))
    monkeypatch.setattr(_win32, "_check_pid_uipi_blocked", lambda pid: False)
    monkeypatch.setattr(_win32, "inspect_window_at", lambda *args: {"hwnd": r.hwnd})
    monkeypatch.setattr("freefall.capture.displays_win.popup_client_rect", lambda hwnd: r.rect)
    monkeypatch.setattr("freefall.capture.displays.cursor_position", lambda: (-1270, -130))
    monkeypatch.setattr("freefall.act.backend.make_input_backend", lambda live: r.backend)
    monkeypatch.setattr(UserInputMonitor, "start", lambda self: r.hooks.append(self))
    monkeypatch.setattr(UserInputMonitor, "stop", lambda self: None)
    r.observe = Mock(side_effect=lambda *a, **kw: r.boxes)
    monkeypatch.setattr(ocr, "observe_window_boxes", r.observe)
    monkeypatch.setattr(controller, "_open_drive", Mock(return_value=(True, "打开盘符")))
    monkeypatch.setattr(_win32, "get_double_click_interval_ms", lambda: 20)
    for k in ("MOVE", "HOLD", "POST"):
        monkeypatch.setenv(f"FREEFALL_CLICK_{k}_MS", "0")
    r.run = lambda task, live=True: app.dispatch("auto", task, live=live, killswitch=r.switch)
    return r


def test_search_then_drive_then_double_click_then_done(rig, monkeypatch):
    r = rig
    r.replies = [{"action": "press_key", "key": "ctrl+f", "active_goal": "我的世界"},
                 {"action": "type_text", "text": "我的世界"},
                 {"action": "press_key", "key": "enter"}]
    result = r.run("搜索我的世界文件夹")
    assert result.meta == {"status": "max_steps", "steps": 3}
    assert r.app.memory.active_goal == "我的世界"
    assert len(r.messages) == 3 and r.observe.call_count == 4
    assert any(c.args[0].kind == "unicode" for c in r.backend.post.call_args_list)

    def drive(letter, live):
        assert (letter, live) == ("D", True)
        r.hwnd, r.title = 29, "本地磁盘 (D:) - 文件资源管理器"
        r.boxes = [ocr.OCRBox("其他", (-900, 10, -840, 70)), ocr.OCRBox("我的世界", (-1300, -150, -1240, -110))]
        return True, "OK"

    monkeypatch.setattr(controller, "_open_drive", drive)
    r.backend.reset_mock()
    r.replies = [{"action": "double_click_id", "id": 2}, {"action": "done", "reason": "已打开"}]
    result = r.run("打开 D 盘")
    assert result.ok and result.meta["status"] == "done" and result.meta["steps"] == 2
    assert not r.app.memory.snapshot() and not r.replies
    events = [c.args[0] for c in r.backend.post.call_args_list]
    assert [e.kind for e in events] == ["mouse_move", "mouse_down", "mouse_up", "mouse_down", "mouse_up"]
    assert all((e.x, e.y) == (-1270, -130) for e in events)
    url, kw = r.messages[3]
    assert url == "https://planner.invalid/v1/chat/completions" and kw["timeout"] <= 3
    assert kw["json"]["model"] == "mock-text"
    data = json.loads(kw["json"]["messages"][1]["content"])
    assert set(data) == {"memory", "hwnd_title", "ocr"}
    assert data["memory"][-2]["utterance"] == "搜索我的世界文件夹"
    assert data["memory"][-1]["active_goal"] == "我的世界"
    assert data["ocr"][1] == {"id": 2, "text": "我的世界"}
    assert "D:" in data["hwnd_title"]
    assert all(isinstance(m["content"], str) for m in kw["json"]["messages"])
    assert not any(k in str(kw["json"]) for k in ("image_url", "base64", "bbox", "-1300"))
    assert r.observe.call_args_list[4].kwargs["use_prefetch"] is False


@pytest.mark.parametrize("word", ["取消", "算了", "停下", "Esc×2"])
def test_cancel_clears_goal(rig, word):
    rig.app.memory.record("搜索文件夹", "搜索", "旧目标")
    assert rig.run(word).meta["cancelled"]
    assert not rig.app.memory.snapshot()
    rig.switch = KillSwitch()
    assert rig.run("打开D盘").ok
    assert not rig.messages


def test_fast_routes_do_not_request_even_with_key(rig, monkeypatch):
    monkeypatch.setattr(controller, "open_windows_target", lambda name: (True, "shortcut"))
    monkeypatch.setattr(_win32, "execute_window_action", lambda *a, **kw: SimpleNamespace(
        ok=True, blocked=False, uipi_blocked=False, message="ok"))
    monkeypatch.setattr(controller, "_popup_target", lambda *a: ((-1270, -130), {}))
    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda i: DisplayGeometry(1, 0, 0, 800, 600))
    monkeypatch.setattr(ocr, "take_prefetched_match", lambda *a: (
        ocr.OCRMatch("设置", "设置", 1, 120, 120, 40, 40), (800, 600)))
    assert rig.run("点击设置", live=False).ok
    for task in ("打开微信", "打开 D 盘", "最大化", "点窗外", "关弹窗", "安全返回"):
        assert rig.run(task).ok
    assert not rig.messages and not rig.observe.called


@pytest.mark.parametrize("current", [False, True])
def test_type_text_uses_only_current_utterance(rig, current):
    rig.app.memory.record("搜索私密编号8726", "查找", "文档")
    text = "新目录" if current else "私密编号8726"
    # Model-provided goal updates cannot give it permission to type historical data.
    rig.replies = [{"action": "type_text", "text": text, "active_goal": text}, {"action": "done"}]
    result = rig.run("搜索新目录")
    typed = [c.args[0].text for c in rig.backend.post.call_args_list if c.args[0].kind == "unicode"]
    assert typed == (["新目录"] if current else [])
    assert result.meta["status"] == ("done" if current else "invalid")


@pytest.mark.parametrize("phrase,engine", [
    ("继续写代码", "codex"), ("接着修 bug", "codex"), ("继续用 DeepSeek 总结", "deepseek"),
    ("接着翻译上一段", "deepseek"),
])
@pytest.mark.parametrize("active", [False, True])
def test_auto_engine_precedes_screen_continuation(rig, monkeypatch, phrase, engine, active):
    if active:
        rig.app.memory.record("搜索文档", "搜索", "文档")
    for name in ("codex", "deepseek"):
        monkeypatch.setattr(rig.app, "run_" + name, Mock(return_value=name))
    assert rig.run(phrase) == engine
    assert not rig.messages and not rig.observe.called


@pytest.mark.parametrize("word", ["继续", "接着"])
def test_auto_continuation_requires_unexpired_goal_or_screen_verb(rig, monkeypatch, word):
    now = [0.0]
    rig.app.memory = SessionMemory(clock=lambda: now[0])
    monkeypatch.setattr(rig.app, "run_deepseek", Mock(return_value="deepseek"))
    assert rig.run(word) == "deepseek"
    rig.app.memory.record("搜索文档", "搜索", "文档")
    now[0] = 60
    assert rig.run(word) == "deepseek"
    assert not rig.observe.called
    rig.replies = [{"action": "done"}, {"action": "done"}]
    assert rig.run(word + "搜索文件夹").channel == "slow-text"
    rig.app.memory.record("搜索文档", "搜索", "文档")
    assert rig.run(word).channel == "slow-text"
    assert len(rig.messages) == 2


def test_no_key_no_capture(rig, monkeypatch):
    monkeypatch.delenv("FREEFALL_SLOW_API_KEY")
    assert rig.run("搜索图片文件夹").meta["status"] == "unconfigured"
    assert not rig.observe.called and not rig.messages


def test_explicit_click_ocr_error_stays_offline(rig, monkeypatch):
    display = DisplayGeometry(1, 0, 0, 800, 600)
    capture = Mock()
    capture.grab.return_value = Image.new("RGB", (800, 600))
    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda i: display)
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda prefer: capture)
    monkeypatch.setattr(_win32, "get_active_target_window_rect", lambda: (0, 0, 800, 600))
    monkeypatch.setattr(ocr, "search_text", Mock(side_effect=RuntimeError("offline")))
    result = rig.run("点击设置")
    assert not result.ok and result.channel == "instant-local"
    assert not rig.messages and not rig.backend.post.called


def test_unchanged_screen_does_not_repeat_action(rig):
    rig.replies = [{"action": "click_id", "id": 1, "active_goal": "目标"}] * 2
    result = rig.run("搜索目标文件夹")
    assert result.ok and result.meta == {"steps": 1, "status": "pending"}
    assert [c.args[0].kind for c in rig.backend.post.call_args_list] == ["mouse_move", "mouse_down", "mouse_up"]
    assert len(rig.app.memory.snapshot()) == 1 and rig.app.memory.active_goal == "目标"


@pytest.mark.parametrize("reply,status", [
    ("not JSON", "invalid"), ('{"action":"done","action":"done"}', "invalid"),
    ({"action": "click_id", "id": 99}, "invalid"), ({"action": "click_id", "id": True}, "invalid"),
    ({"action": "click_id", "id": 1, "x": 5}, "invalid"), ({"action": "press_key", "key": "alt+f4"}, "invalid"),
    ({"action": "open_path", "path": r"\\server\private"}, "invalid"),
    ({"action": "type_text", "text": "未知内容"}, "invalid"),
    ({"action": "shell", "command": "anything"}, "invalid"),
    (httpx.ConnectError("offline"), "offline"), (httpx.ReadTimeout("timeout"), "timeout"),
])
def test_invalid_and_network_failure_never_act(rig, reply, status):
    rig.replies = [reply]
    result = rig.run("找一下文档")
    assert not result.ok and result.meta["status"] == status
    rig.backend.post.assert_not_called()
    assert len(rig.messages) == 1 and rig.run("打开D盘").ok


def test_physical_escape_while_planning(rig, monkeypatch):
    rig.app.memory.record("查找文件", "查找", "文件")
    def stop(*args):
        hook = rig.hooks[-1]
        hook.handle("key_down", ESC_KEYCODE, False, now=1.0)
        hook.handle("key_down", ESC_KEYCODE, False, now=1.3)
        assert not rig.app.memory.snapshot()
        return '{"action":"click_id","id":1}'

    monkeypatch.setattr(planner, "request", stop)
    assert rig.run("继续").meta["cancelled"]
    assert rig.switch.stopped and not rig.app.memory.snapshot()
    rig.backend.post.assert_not_called()


def test_hard_timeout_and_late_result(rig, monkeypatch):
    release = threading.Event()
    returned = threading.Event()

    def delayed_response(*args):
        release.wait(2)
        returned.set()
        return '{"action":"click_id","id":1}'

    monkeypatch.setattr(planner, "REQUEST_TIMEOUT", 0.08)
    monkeypatch.setattr(planner, "request", delayed_response)
    start = time.monotonic()
    try:
        assert rig.run("查找文件夹").meta["status"] == "timeout"
        assert time.monotonic() - start < 0.8
        assert rig.run("打开D盘").ok
    finally:
        release.set()
    assert returned.wait(1)
    rig.backend.post.assert_not_called()


def test_default_vague_command_is_text_only_and_dry_run_is_inert(rig, monkeypatch):
    monkeypatch.delenv("FREEFALL_SLOW_API_KEY")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-deepseek-key")
    rig.boxes = [ocr.OCRBox("fake-deepseek-key", (0, 0, 30, 20))]
    rig.replies = [{"action": "click_id", "id": 1}]
    result = rig.run("请根据当前屏幕内容选择合适的按钮", live=False)
    assert result.ok and result.channel == "slow-text" and result.meta["status"] == "preview"
    kw = rig.messages[0][1]
    assert kw["headers"]["Authorization"] == "Bearer fake-deepseek-key"
    assert "fake-deepseek-key" not in str(kw["json"])
    assert not rig.app.memory.snapshot() and not rig.backend.post.called


def test_stale_window_during_request_is_not_clicked(rig, monkeypatch):
    def change(*args):
        rig.hwnd += 1
        return '{"action":"click_id","id":1}'

    monkeypatch.setattr(planner, "request", change)
    assert rig.run("找一下那个按钮").meta["status"] == "blocked"
    rig.backend.post.assert_not_called()


def test_uipi_before_ocr_and_before_click(rig, monkeypatch):
    monkeypatch.setattr(_win32, "inspect_window_at", lambda x, y: {"hwnd": 17, "uipi_blocked": True})
    rig.replies = [{"action": "click_id", "id": 1}]
    assert rig.run("找一下按钮").meta["uipi_blocked"]
    monkeypatch.setattr(_win32, "inspect_foreground_window", lambda: SimpleNamespace(uipi_blocked=True))
    assert rig.run("找一下按钮").meta["uipi_blocked"]
    assert rig.observe.call_count == len(rig.messages) == 1
    rig.backend.post.assert_not_called()


def test_open_existing_directory_stops_on_observed_goal(rig, monkeypatch, tmp_path):
    folder = tmp_path / "我的世界"
    folder.mkdir()
    rig.replies = [{"action": "open_path", "path": str(folder), "active_goal": "我的世界"}]
    launch = Mock(side_effect=lambda path: setattr(rig, "title", "我的世界 - 文件资源管理器"))
    monkeypatch.setattr(planner.os, "startfile", launch)
    result = rig.run("搜索我的世界文件夹")
    assert result.ok and result.meta == {"steps": 1, "status": "done"}
    assert len(rig.messages) == 1 and rig.observe.call_count == 2
    launch.assert_called_once_with(str(folder))
    assert not rig.app.memory.snapshot()


def test_real_time_ocr_uses_client_physical_coordinates(monkeypatch):
    capture = Mock()
    capture.grab_region.return_value = Image.new("RGB", (2400, 1200))
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda prefer: capture)
    monkeypatch.setattr(ocr, "_run_winrt_pass", lambda image: [
        ocr.OCRBox("文件夹", (200, 100, 300, 140))])
    boxes = ocr.observe_window_boxes(17, (-2500, -400, -100, 800), use_prefetch=False)
    assert boxes[0].bbox == (-2200, -250, -2050, -190)


def test_expired_goal_does_not_reopen_a_search(rig):
    now = [0.0]
    rig.app.memory = SessionMemory(clock=lambda: now[0])
    rig.app.memory.record("搜索测试", "搜索", "测试")
    now[0] = 60.0
    assert rig.run("打开 D 盘").ok
    assert not rig.messages and not rig.observe.called


def test_concurrent_cancel_discards_inflight_action(rig, monkeypatch):
    started, release = threading.Event(), threading.Event()

    def delayed(*args):
        started.set()
        release.wait(2)
        return '{"action":"click_id","id":1}'

    monkeypatch.setattr(planner, "request", delayed)
    outcomes = []
    worker = threading.Thread(target=lambda: outcomes.append(rig.run("搜索目标文件夹")), daemon=True)
    worker.start()
    try:
        assert started.wait(1)
        assert rig.app.dispatch("auto", "算了", live=True).meta["cancelled"]
        worker.join(0.5)
        assert not worker.is_alive() and outcomes[0].meta["cancelled"]
    finally:
        release.set()
    assert not rig.app.memory.snapshot()
    rig.backend.post.assert_not_called()


def test_prefetch_observation_converts_negative_coordinates_and_excludes_overlay(monkeypatch):
    display = DisplayGeometry(1, -1600, -300, 1200, 800, 1.5, True)
    rect = (-1500, -250, -500, 350)
    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda i: display)
    monkeypatch.setattr(ocr, "_foreground", lambda: (17, rect))
    boxes = (ocr.OCRBox("目标", (300, 180, 450, 240)), ocr.OCRBox("浮窗", (600, 180, 750, 240)))
    monkeypatch.setattr(ocr, "_prefetched", ocr._Prefetch(
        17, time.monotonic(), 2.5, display, rect, (1800, 1200), rect, boxes))
    result = ocr.observe_window_boxes(17, rect, exclude_rect=(-1210, -200, -1050, -130))
    assert [(b.text, b.bbox) for b in result] == [("目标", (-1400, -180, -1300, -140))]


def test_hud_over_desktop_slow_path_avoids_false_window_changed(rig, monkeypatch):
    import os
    from freefall.capture import desktop_uia

    own_tk = _win32.ForegroundWindowInfo(
        90, 90, "TkTopLevel", "TkTopLevel", os.getpid(), "Freefall", False, "self_process",
    )
    monkeypatch.setattr(_win32, "inspect_foreground_window", lambda: own_tk)
    monkeypatch.setattr(_win32, "inspect_ocr_target", lambda: None)
    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda i: DisplayGeometry(1, 0, 0, 2560, 1600))
    monkeypatch.setattr(desktop_uia, "list_desktop_icons", lambda: [
        desktop_uia.DesktopIcon("此电脑", (8, 12, 112, 112)),
    ])
    monkeypatch.setattr(desktop_uia, "is_desktop_point_visible", lambda x, y, **kw: True)

    callback = Mock()
    rig.replies = [{"action": "click_id", "id": 1}]
    res = rig.app.dispatch("screen", "给我看看这个页面", guide=True, live=True, on_guide=callback)
    assert res.ok and res.channel == "guide-overlay" and not res.meta["acted"]
    assert callback.call_args.args[0].bbox == (8, 12, 112, 112)
    rig.backend.post.assert_not_called()

    rig.replies = [{"action": "done", "reason": "桌面图标已确认"}]
    res2 = rig.run("帮我看看当前页面有什么报错")
    assert res2.ok and res2.channel == "slow-text" and res2.meta["status"] == "done"
    assert len(rig.messages) == 2


def test_hud_over_desktop_real_mid_task_switch_still_aborts_window_changed(rig, monkeypatch):
    import os
    from freefall.capture import desktop_uia

    own_tk = _win32.ForegroundWindowInfo(
        90, 90, "TkTopLevel", "TkTopLevel", os.getpid(), "Freefall", False, "self_process",
    )
    other_app = _win32.ForegroundWindowInfo(
        888, 888, "Chrome_WidgetWin_1", "Chrome_WidgetWin_1", os.getpid() + 50, "Chrome", False, None,
    )
    fg = [own_tk]
    monkeypatch.setattr(_win32, "inspect_foreground_window", lambda: fg[0])
    monkeypatch.setattr(_win32, "inspect_ocr_target", lambda: None)
    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda i: DisplayGeometry(1, 0, 0, 2560, 1600))
    monkeypatch.setattr(desktop_uia, "list_desktop_icons", lambda: [
        desktop_uia.DesktopIcon("此电脑", (8, 12, 112, 112)),
    ])
    monkeypatch.setattr(desktop_uia, "is_desktop_point_visible", lambda x, y, **kw: True)

    def switch_mid_request(*args):
        fg[0] = other_app
        return '{"action":"click_id","id":1}'

    monkeypatch.setattr(planner, "request", switch_mid_request)
    res = rig.run("给我看看这个页面")
    assert not res.ok and res.meta["status"] == "blocked" and res.meta["reason"] == "window_changed"
    rig.backend.post.assert_not_called()


def test_hud_over_console_window_stays_blocked_and_does_not_fallback_to_desktop(rig, monkeypatch):
    import os

    own_tk = _win32.ForegroundWindowInfo(
        90, 90, "TkTopLevel", "TkTopLevel", os.getpid(), "Freefall", False, "self_process",
    )
    console = _win32.ForegroundWindowInfo(
        303, 303, "CASCADIA_HOSTING_WINDOW_CLASS", "CASCADIA_HOSTING_WINDOW_CLASS",
        os.getpid() + 20, "Windows PowerShell", False, None,
    )
    monkeypatch.setattr(_win32, "inspect_foreground_window", lambda: own_tk)
    monkeypatch.setattr(_win32, "inspect_ocr_target", lambda: (console, (0, 0, 1200, 800)))
    req = Mock(side_effect=AssertionError("console must be blocked before slow request"))
    monkeypatch.setattr(planner, "request", req)

    res = rig.run("给我看看这个页面")
    assert not res.ok and res.meta["status"] == "blocked" and res.meta["reason"] == "console_window"
    req.assert_not_called()
    rig.backend.post.assert_not_called()

    # Direct foreground console (without HUD) must also remain blocked.
    monkeypatch.setattr(_win32, "inspect_foreground_window", lambda: console)
    monkeypatch.setattr(_win32, "inspect_ocr_target", lambda: None)
    res_direct = rig.run("给我看看这个页面")
    assert not res_direct.ok and res_direct.meta["status"] == "blocked"
    req.assert_not_called()


def test_hud_over_uipi_window_blocks_and_desktop_blocks_keyboard_input(rig, monkeypatch):
    import os
    from freefall.capture import desktop_uia

    own_tk = _win32.ForegroundWindowInfo(
        90, 90, "TkTopLevel", "TkTopLevel", os.getpid(), "Freefall", False, "self_process",
    )
    elevated = _win32.ForegroundWindowInfo(
        404, 404, "UnityWndClass", "UnityWndClass", os.getpid() + 30, "AdminApp", True, None,
    )
    monkeypatch.setattr(_win32, "inspect_foreground_window", lambda: own_tk)
    monkeypatch.setattr(_win32, "inspect_ocr_target", lambda: (elevated, (0, 0, 1200, 800)))
    req = Mock(side_effect=AssertionError("uipi window must be blocked before slow request"))
    monkeypatch.setattr(planner, "request", req)
    res = rig.run("给我看看这个页面")
    assert not res.ok and res.meta["uipi_blocked"]
    req.assert_not_called()

    # Desktop view behind HUD must reject direct keyboard injection (never type into HUD/desktop).
    monkeypatch.setattr(_win32, "inspect_ocr_target", lambda: None)
    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda i: DisplayGeometry(1, 0, 0, 2560, 1600))
    monkeypatch.setattr(desktop_uia, "list_desktop_icons", lambda: [
        desktop_uia.DesktopIcon("此电脑", (8, 12, 112, 112)),
    ])
    monkeypatch.setattr(desktop_uia, "is_desktop_point_visible", lambda x, y, **kw: True)
    monkeypatch.setattr(planner, "request", lambda *a: '{"action":"type_text","text":"页面"}')
    res_kb = rig.run("给我看看这个页面")
    assert not res_kb.ok and res_kb.meta["status"] == "invalid" and res_kb.meta["reason"] == "unsafe_target"
    rig.backend.post.assert_not_called()
