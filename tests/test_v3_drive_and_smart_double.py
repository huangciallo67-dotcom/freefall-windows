import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from freefall import _win32 as win, instant
from freefall.agents import controller as ctrl
from freefall.config import Config
from test_windows_controller_fast import screen


@pytest.mark.parametrize("command,drive", [
    ("打开新加卷D", "D"), ("打开D盘", "D"), ("打开本地磁盘E", "E"), ("打开C盘", "C"),
    ("打开系统盘", "F"), ("进入新加卷(D:)", "D"), ("启动ｄ 盘", "D"), ("开启D:", "D"),
    ("运行D:\\", "D"), ("切换到本地磁盘（E：）盘", "E"),
])
def test_drive(monkeypatch, command, drive):
    monkeypatch.setenv("SystemDrive", "F:")
    assert instant.match(command) == instant.Intent("open_drive", text=drive)
    assert instant.is_complete_fast_command(command)


@pytest.mark.parametrize("name", ["A", "B", "C++", "Dota", "B站"])
def test_plain_word(name):
    assert instant.extract_drive_letter(name) is None
    assert instant.match("打开 " + name).kind == "open"


@pytest.mark.parametrize("exists,live", [(True, True), (False, True), (True, False)])
def test_drive_route(monkeypatch, exists, live):
    launch = Mock()
    monkeypatch.setattr(ctrl.os, "startfile", launch)
    monkeypatch.setattr(ctrl.os.path, "isdir", lambda p: exists)
    monkeypatch.setattr(ctrl, "resolve_app_target", Mock(side_effect=AssertionError))
    monkeypatch.setattr("freefall.capture.displays.pick_display", Mock(side_effect=AssertionError))
    result = asyncio.run(ctrl.TriAgentController(Config()).run_screen_task("进入D盘", live=live))
    assert result.ok == exists
    if exists and live:
        launch.assert_called_once_with("D:\\")
    else:
        launch.assert_not_called()
    if not exists:
        assert result.error == "盘符 D:\\ 不存在"


@pytest.mark.parametrize("root,leaf,y,n,reason", [
    ("Progman", "SysListView32", 20, 2, "desktop_icon"),
    ("WorkerW", "SHELLDLL_DefView", 20, 2, "desktop_icon"),
    ("CabinetWClass", "DirectUIHWND", 400, 2, "explorer_list"),
    ("CabinetWClass", "SysTreeView32", 400, 1, "explorer_nav_tree"),
    ("CabinetWClass", "Address Band Root", 400, 1, "explorer_top_bar"),
    ("ExploreWClass", "Microsoft.UI.Content.DesktopChildSiteBridge", 400, 1, "explorer_top_bar"),
    ("CabinetWClass", "DirectUIHWND", 210, 1, "explorer_top_bar"),
    ("Chrome_WidgetWin_1", "DirectUIHWND", 400, 1, "default_single"),
])
def test_smart(monkeypatch, root, leaf, y, n, reason):
    api = Mock()
    api.WindowFromPoint.return_value = 1
    api.GetAncestor.return_value = 2
    api.GetDpiForWindow.return_value = 192

    def rect(hwnd, ptr):
        ptr._obj.top, ptr._obj.right, ptr._obj.bottom = 10, 900, 900
        return True

    api.GetWindowRect.side_effect = rect
    monkeypatch.setattr(win, "ensure_dpi_aware", Mock())
    monkeypatch.setattr(win, "_window_api", lambda: api)
    monkeypatch.setattr(win, "_class_name", lambda _, h: leaf if h == 1 else root)
    result = win.decide_click_count_at(10, y, smart_double=True)
    assert (result.click_count, result.reason) == (n, reason)
    assert result.class_chain == (leaf, root)
    for cmd, expected in [("点击 文件夹", 1), ("选中文件夹", 1), ("双击 某按钮", 2)]:
        intent = instant.match(cmd)
        assert not intent.smart_double
        assert win.decide_click_count_at(10, y, requested_count=intent.count).click_count == expected


@pytest.mark.parametrize("ms,expected", [(500, 60), (100, 40), (0, 60)])
def test_interval(monkeypatch, ms, expected):
    monkeypatch.setattr(win.ctypes.windll.user32, "GetDoubleClickTime", lambda: ms)
    assert win.get_double_click_interval_ms() == expected


@pytest.mark.parametrize("cmd", ["双击确定", "进入确定", "打开确定文件夹"])
def test_stationary_double(screen, monkeypatch, cmd):
    controller, mouse = screen
    monkeypatch.setattr(ctrl, "resolve_app_target", lambda name: None)
    monkeypatch.setattr(ctrl, "open_windows_target", lambda name: (False, "miss"))
    monkeypatch.setattr(win, "get_double_click_interval_ms", lambda: 45)
    if not cmd.startswith("双击"):
        decide = Mock(return_value=win.ClickDecision(2, "desktop_icon"))
        monkeypatch.setattr(win, "decide_click_count_at", decide)
    result = asyncio.run(controller.run_screen_task(cmd, live=True))
    assert result.ok
    if not cmd.startswith("双击"):
        assert decide.call_args.kwargs["smart_double"]
    events = [c.args[0] for c in mouse.post.call_args_list]
    assert [e.kind for e in events] == ["mouse_move", "mouse_down", "mouse_up", "mouse_down", "mouse_up"]
    assert len({(e.x, e.y) for e in events}) == 1
    assert not any(e.reposition for e in events[1:])


def test_ocr_candidate_order(screen, monkeypatch):
    controller, mouse = screen
    match = SimpleNamespace(path=None, ocr_candidates=("Example", "示例", "示例"))
    monkeypatch.setattr(ctrl, "resolve_app_target", lambda name: match)
    monkeypatch.setattr(ctrl, "open_windows_target", lambda name: (False, "miss"))
    monkeypatch.setattr(win, "decide_click_count_at", lambda *args, **kwargs: win.ClickDecision(1, "default_single"))
    hit = SimpleNamespace(x=100, y=100, matched_text="示例文件夹")
    find = Mock(side_effect=[None, None, hit])
    monkeypatch.setattr("freefall.capture.ocr_win.find_text_on_image", find)
    result = asyncio.run(controller.run_screen_task("打开示例文件夹", live=True))
    assert result.ok and result.meta["clicks"] == 1
    assert [c.args[1] for c in find.call_args_list] == ["Example", "示例", "示例文件夹"]
