from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from freefall.commands import Command
from freefall.safety import KillSwitch
from freefall.safety.windows_kernel import WindowsActionKernel


@pytest.fixture
def kernel():
    return WindowsActionKernel()


def test_emergency_stop_and_hook_failure(kernel, monkeypatch):
    switch = KillSwitch()
    assert not switch.on_escape(1)
    assert switch.on_escape(1.5)
    assert kernel.check_killswitch(switch).reason == "emergency_stop"
    monitor = Mock(error="hook failed")
    monkeypatch.setattr("freefall.act.interrupt.UserInputMonitor", Mock(return_value=monitor))
    assert kernel.start_live_monitor(KillSwitch()) == (None, "hook failed")
    monitor.stop.assert_called_once()


@pytest.mark.parametrize("cls", ["ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS", "mintty"])
def test_console(kernel, cls):
    assert kernel.is_console_window(cls)
    fg = lambda: SimpleNamespace(hwnd=1, root_class_name=cls)
    at = lambda x, y: dict(hwnd=1, class_name=cls)
    assert kernel.check_foreground(inspect_fg=fg).reason == "console_window"
    assert kernel.check_point(1, 2, inspect_at=at).reason == "console_window"
    assert kernel.check_point(1, 2, inspect_at=at, allow_console=True).allowed


def test_privilege_and_point_identity(kernel):
    elevated = dict(hwnd=1, uipi_blocked=True)
    assert kernel.check_foreground(inspect_fg=lambda: elevated).uipi_blocked
    assert kernel.check_point(1, 2, inspect_at=lambda *_: elevated).uipi_blocked
    for flag in ("self_window", "overlay"):
        assert kernel.check_point(1, 2, inspect_at=lambda *_: {"hwnd": 1, flag: True}).blocked
    assert kernel.check_point(1, 2, expected_hwnd=2, inspect_at=lambda *_: {"hwnd": 1}).blocked


@pytest.mark.parametrize("cls,allow_desktop_ok", [
    ("Progman", True),
    ("WorkerW", True),
    ("Shell_TrayWnd", False),
    ("Shell_SecondaryTrayWnd", False),
])
def test_shell_and_self(kernel, cls, allow_desktop_ok):
    fg = lambda: dict(hwnd=1, class_name=cls, blocked_reason="protected_shell")
    assert kernel.check_foreground(inspect_fg=fg).reason == "protected_shell"
    res = kernel.check_foreground(inspect_fg=fg, allow_desktop=True)
    assert res.allowed is allow_desktop_ok
    if not allow_desktop_ok:
        assert res.reason == "protected_shell"
    hud = lambda: dict(hwnd=2, blocked_reason="self_process")
    assert kernel.check_foreground(inspect_fg=hud).blocked
    assert kernel.check_foreground(inspect_fg=hud, inspect_ocr=lambda: None, allow_desktop=True).allowed
    assert kernel.check_foreground(inspect_fg=hud, inspect_ocr=lambda: (dict(hwnd=3, uipi_blocked=True), ()),
                                   allow_desktop=True).uipi_blocked


def test_guide_and_rules(kernel, monkeypatch):
    monkeypatch.setattr("freefall.safety.gate.sys", SimpleNamespace(platform="win32"))
    assert kernel.check_command(Command("click", {}, ""), guide=True).reason == "guide_mode"
    assert kernel.check_command(Command("say", {}, ""), guide=True).allowed
    assert kernel.check_command(Command("type", {"text": "del C:\\test"}, "")).reason == "safety_gate_deny"
    delete = Command("press", {"keys": ["shift", "forwarddelete"]}, "")
    assert kernel.check_command(delete).reason == "safety_gate_confirm"
    stopped = KillSwitch()
    stopped.trigger("esc")
    assert kernel.check_command(Command("say", {}, ""), switch=stopped).reason == "emergency_stop"


def test_open(kernel):
    for target in ("", " ", "cmd /c del", "calc & whoami", "powershell -enc abc", "pwsh.exe", "abc\n",
                   "calc|dir", "foo;bar", "a`b", "a$b", "a>b", "a<b",
                   "rundll32.exe user32.dll", "mshta http://x", "wscript foo.vbs",
                   "javascript:alert(1)", "file:///C:/Windows/win.ini", "ms-msdt:/id"):
        assert kernel.validate_open_target_safe(target).blocked
    for target in ("D:", "明日方舟", "Limbus Company"):
        assert kernel.validate_open_target_safe(target).allowed
