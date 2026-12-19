"""Offline popup routing and Win32 input isolation. Never inject real input."""
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

pytest.importorskip("cv2")
from PIL import Image, ImageDraw

from freefall import instant
from freefall.agents.controller import TriAgentController, classify_target
from freefall.capture.icon_match import MIN_CLOSE_SCORE, edge_points, find_blank_edge, find_close_icon
from freefall.config import Config
from freefall.safety import KillSwitch

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows popup commands")


def cross(image, center, radius, color, stroke):
    x, y = center
    draw = ImageDraw.Draw(image)
    for sign in (1, -1):
        draw.line((x - radius, y - radius * sign, x + radius, y + radius * sign), color, stroke)


@pytest.mark.parametrize("rect", [(0, 0, 2560, 1600), (-1920, -220, -50, 860), (51, 80, 371, 320)])
def test_edge_coordinates_are_inset(rect):
    l, t, r, b = rect
    points = edge_points(rect)
    assert points
    for x, y in points:
        assert l + 20 <= x < r - 20 and t + 64 < y < b - 64
        assert min(x-l, r-x) < (r-l) * 0.10
    image = Image.new("L", (r-l, b-t), 120)
    assert find_blank_edge(image, (l, t)) == points[0]
    for x, y in points:
        image.putpixel((x-l, y-t), 255)
    assert find_blank_edge(image, (l, t)) is None


def test_small_and_invalid_rectangles_have_no_fallback():
    for rect in ((0, 0, 90, 110), (40, 20, 750, 70), (-500, -10, -700, 800)):
        assert not edge_points(rect)


def test_client_rect_excludes_caption_and_taskbar_on_secondary(monkeypatch):
    from ctypes import wintypes
    from freefall.capture import displays_win

    api = Mock()
    api.IsIconic.return_value = False

    def work_area(monitor, info):
        info._obj.rcWork = wintypes.RECT(-2560, -200, 0, 1340)
        return True

    def client(hwnd, rect):
        rect._obj.right, rect._obj.bottom = 2560, 1550
        return True

    def origin(hwnd, point):
        point._obj.x, point._obj.y = -2560, -150
        return True

    api.GetMonitorInfoW.side_effect = work_area
    api.GetClientRect.side_effect = client
    api.ClientToScreen.side_effect = origin
    monkeypatch.setattr(displays_win, "user32", api)
    assert displays_win.popup_client_rect(17) == (-2560, -150, 0, 1340)
    api.IsIconic.return_value = True
    assert displays_win.popup_client_rect(17) is None


@pytest.mark.parametrize("radius,stroke,bg,fg", [
    (8, 2, 240, 10), (12, 3, 10, 225), (18, 4, 200, 50), (28, 6, 40, 250), (48, 10, 10, 255),
])
def test_multiscale_close_physical_coordinates(radius, stroke, bg, fg):
    image = Image.new("L", (2560, 1600), bg)
    cross(image, (2050, 292), radius, fg, stroke)
    hit = find_close_icon(image, (-2560, -400))
    assert hit and MIN_CLOSE_SCORE <= hit.score <= 1
    assert hit.center == pytest.approx((-510, -108), abs=1)
    assert hit.bbox[2] - hit.bbox[0] >= radius * 2


def test_reject_distractors_and_title_bar():
    image = Image.new("L", (1200, 800), 100)
    draw = ImageDraw.Draw(image)
    draw.ellipse((710, 170, 756, 216), outline=255, width=3)
    draw.rectangle((880, 150, 920, 190), outline=0, width=4)
    draw.line((580, 110, 620, 150), 250, 4)
    draw.line((970, 210, 1030, 210), 255, 5)
    draw.line((1000, 180, 1000, 240), 255, 5)
    cross(image, (1180, 20), 10, 255, 2)
    cross(image, (800, 280), 14, 108, 3)
    assert find_close_icon(image) is None


def test_best_score_wins_and_configured_threshold_is_enforced():
    image = Image.new("L", (1000, 600), 40)
    cross(image, (890, 150), 16, 220, 3)
    cross(image, (650, 200), 8, 220, 2)
    hit = find_close_icon(image)
    assert hit and hit.center == (890, 150)
    assert find_close_icon(image, min_score=0.999) is None


@pytest.mark.parametrize("kind,phrases", [
    ("popup_edge", "点窗外 点空白 点边缘"),
    ("popup_close", "点叉号 点关闭图标 关弹窗"),
    ("safe_back", "按返回 退一下 安全返回"),
])
def test_popup_commands_are_local_and_complete(kind, phrases):
    for word in phrases.split():
        assert instant.match(word).kind == kind
        assert classify_target(word) == "screen" and instant.is_complete_fast_command(word)
    assert not instant.is_complete_fast_command("点击")
    assert instant.match("关闭窗口").kind == "window_action"


@pytest.fixture
def rig(monkeypatch):
    from freefall import _win32
    from freefall.act import interrupt
    from freefall.capture import displays_win

    app = TriAgentController(Config())
    capture, backend = Mock(), Mock()
    info = SimpleNamespace(hwnd=17, root_hwnd=17, safe=True, uipi_blocked=False)
    rect = (-1600, -200, -400, 600)
    image = Image.new("L", (1200, 800), 70)
    capture.grab_region.return_value = image
    monkeypatch.setattr(_win32, "inspect_foreground_window", lambda: info)
    monkeypatch.setattr(_win32, "inspect_window_at", lambda x, y: {"hwnd": 17})
    monkeypatch.setattr(displays_win, "popup_client_rect", lambda hwnd: rect)
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda prefer: capture)
    monkeypatch.setattr("freefall.act.backend.make_input_backend", lambda live: backend)
    monkeypatch.setattr("freefall.capture.displays.cursor_position", lambda: (-600, -60))
    monkeypatch.setattr(interrupt.UserInputMonitor, "start", lambda self: self)
    monkeypatch.setattr(interrupt.UserInputMonitor, "stop", lambda self: None)
    for key in ("MOVE", "HOLD", "POST"):
        monkeypatch.setenv(f"FREEFALL_CLICK_{key}_MS", "0")
    return SimpleNamespace(run=lambda word, **kw: app.dispatch("auto", word, **kw),
                           info=info, capture=capture, image=image, backend=backend)


def test_live_close_matches_once_and_edge_dry_run_does_not_click(rig):
    cross(rig.image, (1000, 140), 16, 240, 3)
    result = rig.run("点空白")
    assert result.ok and result.meta["x"] < -1400 and result.meta["y"] == 200
    rig.backend.post.assert_not_called()
    result = rig.run("关弹窗", live=True)
    assert result.ok and result.channel == "instant-local"
    assert (result.meta["x"], result.meta["y"]) == (-600, -60)
    rig.capture.grab_region.assert_called_with(-1600, -200, 1200, 800, 1200)
    assert [call.args[0].kind for call in rig.backend.post.call_args_list] == [
        "mouse_move", "mouse_down", "mouse_up"]


def test_miss_capture_failure_and_small_window_never_click(rig, monkeypatch):
    assert rig.run("点叉号", live=True).meta["status"] == "miss"
    rig.capture.grab_region.side_effect = PermissionError("blocked")
    assert rig.run("关弹窗", live=True).meta["status"] == "error"
    monkeypatch.setattr("freefall.capture.displays_win.popup_client_rect", lambda hwnd: (0, 0, 100, 80))
    assert rig.run("点边缘", live=True).meta["status"] == "too_small"
    rig.backend.post.assert_not_called()
    rig.backend.safe_back.assert_not_called()


def test_uipi_occlusion_and_cursor_drift(rig, monkeypatch):
    rig.info.uipi_blocked = True
    for word in ("点窗外", "关弹窗", "安全返回"):
        assert rig.run(word, live=True).meta["uipi_blocked"]
    rig.info.uipi_blocked = False
    assert not rig.run("点窗外", live=True, exclude_rect=(-1600, 0, -1300, 500)).ok
    monkeypatch.setattr("freefall._win32.inspect_window_at", lambda x, y: {"hwnd": 28})
    assert not rig.run("点空白", live=True).ok
    rig.backend.post.assert_not_called()
    monkeypatch.setattr("freefall._win32.inspect_window_at", lambda x, y: {"hwnd": 17})
    assert not rig.run("点窗外", live=True).ok
    assert [call.args[0].kind for call in rig.backend.post.call_args_list] == ["mouse_move"]


def test_stop_while_capture_is_blocked(rig):
    switch, release = KillSwitch(), threading.Event()

    def slow(*args):
        switch.trigger("Esc pressed twice")
        release.wait(2)
        return rig.image

    rig.capture.grab_region.side_effect = slow
    try:
        assert rig.run("点窗外", live=True, killswitch=switch).meta["cancelled"]
        rig.backend.post.assert_not_called()
    finally:
        release.set()


def test_switch_during_capture_never_uses_stale_frame(rig):
    def switch(*args):
        rig.info.hwnd = 28
        return rig.image

    rig.capture.grab_region.side_effect = switch
    assert rig.run("点窗外", live=True).meta["cancelled"]
    rig.backend.post.assert_not_called()


def test_hook_failure_blocks_safe_back(rig, monkeypatch):
    from freefall.act.interrupt import UserInputMonitor

    monkeypatch.setattr(UserInputMonitor, "start", lambda self: setattr(self, "error", "unavailable"))
    assert rig.run("安全返回", live=True).meta["blocked"]
    rig.backend.safe_back.assert_not_called()


def test_safe_back_tagged_batches_do_not_consume_physical_escape(rig, monkeypatch):
    from freefall._win32 import OUR_TAG
    from freefall.act.interrupt import UserInputMonitor
    from freefall.act.interrupt_win import KBDLLHOOKSTRUCT, WM_KEYDOWN, WM_KEYUP, key_event
    from freefall.act.windows import KEYEVENTF_KEYUP, WindowsBackend

    backend = WindowsBackend.__new__(WindowsBackend)
    backend._user32 = SimpleNamespace(MapVirtualKeyW=lambda vk, mode: 1)
    batches = []
    backend._dispatch = batches.append
    monkeypatch.setattr("freefall.act.backend.make_input_backend", lambda live: backend)
    switch, on_kill = KillSwitch(), Mock()
    monitor = UserInputMonitor(switch, on_kill=on_kill)
    physical = key_event(WM_KEYDOWN, KBDLLHOOKSTRUCT(0x1B, 1, 0, 0, 0))
    assert rig.run("按返回").ok and not batches
    for index, word in enumerate(("退一下", "按返回", "安全返回")):
        if index == 2:
            monitor.handle(*physical, now=1.2)
        assert rig.run(word, live=True, killswitch=switch).ok
        assert len(batches) == index + 1
        down, up = (event.ki for event in batches[-1])
        assert down.wVk == up.wVk == 0x1B
        assert down.dwExtraInfo == up.dwExtraInfo == OUR_TAG
        assert not down.dwFlags & KEYEVENTF_KEYUP and up.dwFlags & KEYEVENTF_KEYUP
        for msg, key in ((WM_KEYDOWN, down), (WM_KEYUP, up)):
            parsed = key_event(msg, KBDLLHOOKSTRUCT(key.wVk, key.wScan, 0, 0, key.dwExtraInfo))
            if parsed:
                monitor.handle(*parsed, now=1.0 + index * 0.15)
        assert not switch.stopped
    monitor.handle(*physical, now=1.4)
    assert switch.stopped
    on_kill.assert_called_once()
    assert not rig.run("安全返回", live=True, killswitch=switch).ok and len(batches) == 3
