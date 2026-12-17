import asyncio
import os
from unittest.mock import Mock

import pytest

from freefall import _win32 as win, instant
from freefall.agents.controller import classify_target, TriAgentController
from freefall.config import Config


@pytest.mark.parametrize("action,commands", [
    ("close_window", "关闭窗口 关闭这个窗口 关闭当前窗口 关掉窗口 关掉这个窗口 关掉当前窗口 退出当前窗口"),
    ("close_tab", "关闭标签页 关掉标签页 关闭这个标签 关闭当前标签 关闭这个标签页 关闭当前标签页 关掉这个网页 关闭网页 关掉网页"),
    ("minimize", "最小化 最小化窗口 缩小窗口 最小化这个窗口 最小化当前窗口"),
    ("maximize", "最大化 最大化窗口 放大窗口 最大化这个窗口 最大化当前窗口"),
])
def test_actions(action, commands):
    for cmd in commands.split():
        assert instant.match(cmd) == instant.Intent("window_action", text=action)
        assert instant.is_complete_fast_command(cmd)
        assert classify_target(cmd) == "screen"


def test_prefix():
    for cmd in "关闭 关掉 退出 打开 进入".split():
        assert not instant.is_complete_fast_command(cmd)
    assert classify_target("进入下载") == "screen"


@pytest.fixture
def api(monkeypatch):
    windows = Mock()
    windows.GetForegroundWindow.return_value = 1
    windows.GetAncestor.return_value = 2
    windows.ShowWindow.return_value = 0
    windows.GetWindowThreadProcessId.side_effect = lambda h, ptr: setattr(ptr._obj, "value", os.getpid() + 1)
    monkeypatch.setattr(win, "_window_api", lambda: windows)
    monkeypatch.setattr(win, "_class_name", lambda api, h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(win, "_check_pid_uipi_blocked", lambda pid: False)
    return windows


@pytest.mark.parametrize("case", ["none", "self", "child", "desktop_child", *win.PROTECTED_SHELL_CLASSES])
def test_guard(api, monkeypatch, case):
    if case == "none":
        api.GetForegroundWindow.return_value = 0
    elif case in ("self", "child"):
        own = 1 if case == "child" else 2
        api.GetWindowThreadProcessId.side_effect = lambda h, ptr: setattr(ptr._obj, "value", os.getpid() + (h != own))
    elif case == "desktop_child":
        monkeypatch.setattr(win, "_class_name", lambda api, h: "SysListView32" if h == 1 else "Progman")
    else:
        monkeypatch.setattr(win, "_class_name", lambda api, h: case)
    send = Mock()
    for action in ("close_window", "close_tab", "minimize", "maximize"):
        res = win.execute_window_action(action, send_hotkey=send)
        assert res.blocked and not res.ok and not res.uipi_blocked and res.message
    send.assert_not_called()
    api.ShowWindow.assert_not_called()


def test_normal(api):
    send = Mock()
    for action, keys in [("close_window", ["alt", "f4"]), ("close_tab", ["ctrl", "w"])]:
        assert win.execute_window_action(action, send_hotkey=send).ok
        send.assert_called_with(keys)
    for action, code in [("minimize", 6), ("maximize", 3)]:
        assert win.execute_window_action(action).ok
        api.ShowWindow.assert_called_with(2, code)
    send.side_effect = OSError("failure")
    assert not win.execute_window_action("close_tab", send_hotkey=send).ok


@pytest.mark.parametrize("elevated", [True, False])
def test_denied(api, monkeypatch, elevated):
    monkeypatch.setattr(win, "_check_pid_uipi_blocked", lambda pid: elevated)
    api.ShowWindow.side_effect = lambda *args: win.ctypes.set_last_error(5)
    result = win.execute_window_action("minimize")
    assert not result.ok and result.uipi_blocked and not result.blocked and "管理员" in result.message
    assert api.ShowWindow.call_count == int(not elevated)
    ctrl = TriAgentController(Config())
    result = asyncio.run(ctrl.run_screen_task("最大化", live=True))
    assert not result.ok and result.meta == {"blocked": False, "uipi_blocked": True}


@pytest.mark.parametrize("action,modifier,key", [("close_tab", "control", "w"), ("close_window", "option", "f4")])
def test_default_backend(api, monkeypatch, action, modifier, key):
    backend = Mock()
    monkeypatch.setattr("freefall.act.windows.WindowsBackend", lambda: backend)
    assert win.execute_window_action(action).ok
    assert [(c.args[0].kind, c.args[0].key) for c in backend.post.call_args_list] == [
        ("key_down", modifier), ("key_down", key), ("key_up", key), ("key_up", modifier),
    ]
